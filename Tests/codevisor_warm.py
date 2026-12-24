"""Two-client follow-up for already-built worktrees, separate from the 20-client batches.

Use the tagged pool immediately after its measured run if disk space is tight.
Each mode creates two additional disposable worktrees. It primes both with
the first edit, changes the same Swift files and assertion values, then times
the second request. Only the second requests are compared across modes.
"""

import argparse
import concurrent.futures as cf
import csv
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from codevisor_bench import (
    CONTROL,
    GIB,
    MARKER,
    REVISION,
    TOOL,
    clean_build,
    cmd,
    digest,
    edit,
    manifest,
    parse,
    verify,
    write_csv,
)
from verify_codevisor import count, events, fingerprint, read

if not __debug__:
    raise RuntimeError("Run these checks without -O.")


def run(lab, mode, tag, native):
    assert re.fullmatch("[a-zA-Z0-9_-]+", tag)
    assert (lab / MARKER).read_text().strip() == REVISION
    assert (lab / "batches" / native / "summary.json").is_file()
    assert mode in ("native", "full", "affected")
    with (lab / "workload.csv").open() as f:
        cases = list(csv.DictReader(f))[:2]
    home = lab / "pool" / tag
    setup = json.loads((lab / "batches" / tag / "settings.json").read_text())
    assert setup["mode"] == mode and setup["workers"] == 2
    if mode != "native":
        assert digest(TOOL) == setup["executable_sha256"]
        assert len(list(home.glob("v1/*/worker-*/codevisor/context"))) == 2
    if shutil.disk_usage(lab).free < (27 if mode == "native" else 11) * GIB:
        raise RuntimeError("Insufficient free disk space for two more clients")
    out = lab / "repeat" / tag
    out.mkdir(exist_ok=False, parents=True)
    graph = manifest(lab / "cv")
    roots = {}
    for index in (1, 2):
        p = out / f"w{index:02}"
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "add",
                "--quiet",
                "--detach",
                p,
                REVISION,
            ],
            cwd=lab / "cv",
            check=True,
        )
        assert p.resolve() == p
        assert (
            Path(cmd(p, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
            == lab / "cv/.git"
        )
        (p / "node_modules").mkdir(exist_ok=True)
        (p / "node_modules/.bin").symlink_to(
            (lab / f"wt/w{index:02}/node_modules/.bin").resolve(), target_is_directory=True
        )
        roots[index] = p

    operation = (
        CONTROL
        if mode == "native"
        else [str(TOOL), "codevisor"] + (["--full"] if mode == "full" else [])
    )
    env = dict(
        os.environ,
        PECKISH_HOME=str(home),
        PECKISH_BUDGET="14",
        PECKISH_JOBS="7",
        PECKISH_WORKERS="2",
    )

    for turn in ["prime", "repeat"]:
        phase = out / turn
        phase.mkdir()
        gate = threading.Barrier(3)
        work = []
        for index in [1, 2]:
            p = roots[index]
            _, _, witness, files = edit(p, index, graph, second=turn == "repeat")
            lint = ["swift", "format", "lint", "--strict", *files]
            if subprocess.run(lint, cwd=p, capture_output=True, check=False).returncode:
                subprocess.run(
                    ["swift", "format", "format", "--in-place", *files], cwd=p, check=True
                )
                subprocess.run(lint, cwd=p, check=True)
            item = dict(
                cases[index - 1],
                witness=witness,
                source_sha256=digest(p / files[0]),
                test_sha256=digest(p / files[1]),
            )
            if turn == "prime":
                assert item == cases[index - 1]
            else:
                assert all(
                    item[k] != cases[index - 1][k]
                    for k in ("witness", "source_sha256", "test_sha256")
                )
            verify(p, item)
            dry = cmd(p, *CONTROL, "--dry-run")
            assert dry.count("  run  ") == 3 and "--skip-hardware-codec-tests" in dry
            work.append(item)

        clock = {}

        def client(item, phase=phase, gate=gate, turn=turn, clock=clock):
            index = int(item["agent"])
            p = roots[index]
            fp = phase / f"{index:02}.log"
            plan = json.loads((lab / "plans" / f"{index:02}.json").read_text())
            gate.wait(timeout=60)
            with fp.open("wb") as output:
                proc = subprocess.run(
                    ["/usr/bin/time", "-lp", *operation],
                    cwd=p,
                    env=env,
                    stdout=output,
                    stderr=output,
                    check=False,
                )
            end = time.perf_counter()
            text = fp.read_text(errors="replace")
            if mode == "native":
                f = phase / f"{index:02}-swift.log"
                shutil.copyfile(p / "tmp/build/check/swift_test.log", f)
                stream = f.read_text(errors="replace")
            else:
                stream = text
            result = parse(item, plan, mode, text, stream, proc.returncode)
            assert not result["problems"], result
            assert mode == "native" or result["origin"] == "incremental"
            expected = read(lab, native, index, "native")
            if mode == "affected":
                expected = {k: v for k, v in expected.items() if k[0] in plan["tests"]}
            actual = events(stream)
            assert actual == expected
            verify(p, item)
            passed, skipped = count(actual)
            assert passed + skipped == result["tests"]
            return dict(
                mode=mode,
                turn=turn,
                agent=index,
                module=item["module"],
                feature=item["feature"],
                source_sha256=item["source_sha256"],
                test_sha256=item["test_sha256"],
                witness=item["witness"],
                completion_s=round(end - clock["start"], 3),
                cpu_s=result["cpu_s"],
                user_s=result["user_s"],
                sys_s=result["sys_s"],
                swiftpm_build_s=result["swiftpm_build_s"],
                worker=result["worker"],
                passed=passed,
                skipped=skipped,
                test_bundles=result["bundles"],
                net_hash=result["network_hash"],
                event_digest=fingerprint(actual),
            )

        with cf.ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(client, r) for r in work]
            clock["start"] = time.perf_counter()
            gate.wait(timeout=60)
            data = [job.result() for job in jobs]
        write_csv(phase / "results.csv", data)
        print(
            mode,
            turn,
            round(sum(v["cpu_s"] for v in data), 2),
            "CPU seconds",
            max(v["completion_s"] for v in data),
            "seconds elapsed",
            flush=True,
        )
        if mode == "native" and turn == "repeat":
            for p in roots.values():
                clean_build(p)


def publish(lab, output, tags):
    rows = []
    for mode, tag in tags.items():
        folder = lab / "repeat" / tag
        with (folder / "repeat/results.csv").open() as f:
            batch = list(csv.DictReader(f))
        with (folder / "prime/results.csv").open() as f:
            first = {r["agent"]: r for r in csv.DictReader(f)}
        assert len(batch) == len(first) == 2
        for row in batch:
            i = row["agent"]
            assert first[i]["mode"] == row["mode"] == mode
            assert all(first[i][k] != row[k] for k in ["source_sha256", "test_sha256", "witness"])
            row["previous_worker"] = first[i]["worker"]
            log = (folder / "repeat" / f"{int(i):02}.log").read_text(errors="replace")
            change = re.search(r"incremental · (\d+) files? updated", log)
            row["files_updated"] = change[1] if change else ""
        rows.extend(batch)
    assert len({x["net_hash"] for x in rows}) == 1
    for index in ["1", "2"]:
        entries = [x for x in rows if x["agent"] == index]
        assert len(entries) == 3
        assert entries[0]["event_digest"] == entries[1]["event_digest"]
        for key in ["source_sha256", "test_sha256", "witness"]:
            assert len({e[key] for e in entries}) == 1
    write_csv(output / "repeat.csv", rows)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode", choices=["native", "full", "affected", "publish"])
    ap.add_argument("lab", type=Path)
    ap.add_argument("--tag")
    ap.add_argument("--native", default="native")
    ap.add_argument("--full", default="full")
    ap.add_argument("--affected", default="affected")
    ap.add_argument("--output", type=Path)
    args = ap.parse_args()
    if args.mode == "publish":
        if not args.output:
            ap.error("--output is required with publish")
        publish(
            args.lab.resolve(),
            args.output,
            {m: getattr(args, m) for m in ("native", "full", "affected")},
        )
    else:
        run(args.lab.resolve(), args.mode, args.tag or args.mode, args.native)
