#!/usr/bin/env python3
"""Compare complete Codevisor Swift CI lanes with Peckish in disposable worktrees."""

import argparse
import concurrent.futures as cf
import csv
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

from codevisor_changes import CASES, REVISION, edit, manifest
from object_evidence import record
from sample_builds import sample

if not __debug__:
    raise RuntimeError("Run without -O so that checkout and evidence checks are active.")

TOOL = Path(__file__).resolve().parents[1] / "peckish"
CONTROL = ["node", "scripts/check.mjs", "--base=HEAD", "--lanes=swift-style,swift"]
MARKER = ".peckish-codevisor-benchmark"
GIB = 1024**3


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cmd(cwd, *args):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def plans(lab, rows):
    dst = lab / "plans"
    dst.mkdir(exist_ok=True)
    for row in rows:
        i = int(row["agent"])
        p = lab / "wt" / f"w{i:02}"
        data = json.loads(cmd(p, TOOL, "plan", "--json"))
        assert set(data["changedTargets"]) == {row["module"], row["module"] + "Tests"}
        assert row["module"] + "Tests" in data["tests"]
        assert data["totalTests"] == 22
        (dst / f"{i:02}.json").write_text(json.dumps(data, indent=2))


def prepare(lab, repo):
    if lab.exists() and any(lab.iterdir()):
        raise RuntimeError("Prepare needs an empty scratch directory.")
    lab.mkdir(parents=True, exist_ok=True)
    repo = repo.resolve()
    if cmd(repo, "git", "rev-parse", "--verify", REVISION + "^{commit}") != REVISION:
        raise RuntimeError("The trusted clone needs the pinned revision.")
    root = lab / "cv"
    subprocess.run(["git", "init", "--quiet", root], check=True)
    subprocess.run(["git", "fetch", "--no-tags", "--depth=1", repo, REVISION], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "checkout", "--quiet", "--detach", REVISION],
        cwd=root,
        check=True,
    )
    subprocess.run(["bun", "install", "--frozen-lockfile"], cwd=root, check=True)
    subprocess.run(["node", "scripts/net-artifact.mjs", "ensure-swift"], cwd=root, check=True)
    graph = manifest(root)
    (lab / "wt").mkdir()
    rows = []
    for i in range(1, len(CASES) + 1):
        p = lab / "wt" / f"w{i:02}"
        # No per-checkout reinstall. All clients use the same pinned tool binaries.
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
            cwd=root,
            check=True,
        )
        (p / "node_modules").mkdir(exist_ok=True)
        (p / "node_modules/.bin").symlink_to(root / "node_modules/.bin", target_is_directory=True)
        mod, name, witness, files = edit(p, i, graph)
        lint = ["swift", "format", "lint", "--strict", *files]
        if subprocess.run(lint, cwd=p, capture_output=True, check=False).returncode:
            subprocess.run(["swift", "format", "format", "--in-place", *files], cwd=p, check=True)
            subprocess.run(lint, cwd=p, check=True)
        dry = cmd(p, *CONTROL, "--dry-run")
        assert "node scripts/test-swift.mjs" in dry
        rows.append(
            dict(
                agent=i,
                module=mod,
                feature=name,
                witness=witness,
                production=files[0],
                test=files[1],
                source_sha256=digest(p / files[0]),
                test_sha256=digest(p / files[1]),
                skip_hardware="--skip-hardware-codec-tests" in dry,
            )
        )
    write_csv(lab / "workload.csv", rows)
    plans(lab, rows)
    (lab / MARKER).write_text(REVISION)


def write_csv(file, rows):
    with open(file, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def root_for(lab, index):
    p = lab / "wt" / f"w{index:02}"
    assert p.resolve() == p
    assert p.joinpath(".git").is_file()
    assert (
        Path(cmd(p, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        == lab / "cv/.git"
    )
    return p


def verify(p, item):
    assert cmd(p, "git", "rev-parse", "HEAD") == REVISION
    assert digest(p / item["production"]) == item["source_sha256"]
    assert digest(p / item["test"]) == item["test_sha256"]
    assert sorted(
        cmd(p, "git", "status", "--porcelain", "--untracked-files=all").splitlines()
    ) == sorted(["?? " + item[k] for k in ("production", "test")]), f"Unexpected changes in {p}"


def clean_build(p):
    q = p / "packages/swift/.build"
    if q.exists():
        if q.resolve() != q or q.is_symlink():
            raise ValueError("Refusing to remove a symbolic build directory.")
        shutil.rmtree(q)


def match(pattern, data, default=""):
    m = re.search(pattern, data, re.M)
    return m.group(1) if m else default


def parse(item, plan, mode, text, stream, status):
    agent = int(item["agent"])
    times = dict(re.findall(r"^(real|user|sys)\s+([0-9]+(?:\.[0-9]+)?)\s*$", text, re.M))
    counts = [
        int(n)
        for n in re.findall(r"Test run with (\d+) tests? (?:in \d+ suites? )?passed ", stream)
    ]
    tests = sum(counts)
    expected = item["witness"]
    markers = re.findall(r"^PECKISH-WITNESS-.*$", stream, re.M)
    names = sorted(
        re.findall(r"^.\s+Test (?!run with )(.+?) passed after [0-9.]+ seconds?\.$", stream, re.M)
    )
    style = all("✓ " + t in text for t in ("swift:format:check", "swift:lint"))
    selected = len(plan["tests"]) if mode == "affected" else 22
    actual = 22 if mode == "native" else int(match(r"\[peckish\] (\d+)/22 test targets", text, -1))
    checks = dict(
        exit_ok=status == 0,
        marker_ok=markers == [expected],
        style_ok=style,
        coverage_ok=selected == actual and tests > 0 and len(counts) >= selected,
        time_ok=all(k in times for k in ("real", "user", "sys")),
        native_build_ok="Build complete!" in stream,
        network_ok="reusing the shared build" in stream,
    )
    err = ",".join(k for k, v in checks.items() if not v)
    row = dict(
        agent=agent,
        module=item["module"],
        mode=mode,
        status=status,
        problems=err,
        wall_s=float(times.get("real", 0)),
        user_s=float(times.get("user", 0)),
        sys_s=float(times.get("sys", 0)),
        cpu_s=round(float(times.get("user", 0)) + float(times.get("sys", 0)), 2),
        swiftpm_build_s=float(match(r"Build complete! \(([0-9.]+) sec", stream, 0)),
        tests=tests,
        bundles=selected,
        summaries=len(counts),
        witness=markers[0] if len(markers) == 1 else "",
        network_hash=match(r"codevisor-net build:swift ([a-f0-9]+)", stream),
        worker=match(r"\[peckish\] worker-(\d+)", text),
        setup_ms=match(r"files updated · setup (\d+) ms", text),
        origin=match(r"worker-\d+ · (cold|incremental) ·", text),
        pass_names_sha256=hashlib.sha256(json.dumps(names).encode()).hexdigest(),
        passed_name_lines=len(names),
        **checks,
    )
    return row


def run(lab, args):
    mode, tag = args.mode, args.tag or args.mode
    if not re.fullmatch(r"[0-9a-zA-Z_-]+", tag):
        raise ValueError("Invalid batch identifier")
    if (lab / MARKER).read_text().strip() != REVISION:
        raise RuntimeError("Use a scratch directory generated by prepare.")
    jobs, workers, budget = args.jobs, args.workers, args.budget
    if not 1 <= workers <= 4 or not 1 <= jobs <= budget <= 128:
        raise ValueError("Invalid CPU or worker settings")
    with open(lab / "workload.csv") as f:
        rows = list(csv.DictReader(f))
    assert [int(r["agent"]) for r in rows] == list(range(1, 21))
    if args.agents:
        ids = list(map(int, args.agents.split(",")))
        assert len(set(ids)) == len(ids) and all(1 <= i <= 20 for i in ids)
        rows = [rows[i - 1] for i in ids]
    outputs = lab / "batches" / tag
    outputs.mkdir(parents=True, exist_ok=False)
    home = lab / "pool" / tag
    assert not home.exists()
    if shutil.disk_usage(lab).free < (10 * workers + 9) * GIB:
        raise RuntimeError("Not enough free space before the batch.")
    for item in rows:
        i = int(item["agent"])
        p = root_for(lab, i)
        verify(p, item)
        # dump-package can leave a few metadata files even without a build.
        scratch = p / "packages/swift/.build"
        if scratch.exists() and {f.name for f in scratch.iterdir()} <= {
            ".buildSystem_debug",
            ".lock",
            "CACHEDIR.TAG",
        }:
            clean_build(p)
        assert not scratch.exists(), f"Existing SwiftPM state in {p}"
        state = p / "tmp/build/check"
        assert state.resolve() == state
        # Only these scratch worktrees exist under the benchmark marker.
        if state.exists():
            shutil.rmtree(state)
        dry = cmd(p, *CONTROL, "--dry-run")
        assert dry.count("  run  ") == 3 and "node scripts/test-swift.mjs" in dry, dry
        assert ("--skip-hardware-codec-tests" in dry) == (item["skip_hardware"] == "True")
    env = dict(
        os.environ,
        PECKISH_HOME=str(home),
        PECKISH_BUDGET=str(budget),
        PECKISH_WORKERS=str(workers),
        PECKISH_JOBS=str(jobs),
    )
    operation = (
        CONTROL
        if mode == "native"
        else [str(TOOL), "codevisor"] + (["--full"] if mode == "full" else [])
    )
    cfg = dict(
        mode=mode,
        tag=tag,
        revision=REVISION,
        jobs=jobs,
        workers=workers,
        budget=budget,
        command=operation,
        executable_sha256=digest(TOOL),
        requests=len(rows),
        start=time.time(),
        node=cmd(lab, "node", "--version"),
        bun=cmd(lab, "bun", "--version"),
        swift=cmd(lab, "swift", "--version"),
        xcode=cmd(lab, "xcodebuild", "-version"),
        initial_free_gib=round(shutil.disk_usage(lab).free / GIB, 2),
    )
    (outputs / "settings.json").write_text(json.dumps(cfg, indent=2))
    print("ready", json.dumps(cfg), flush=True)
    if args.sample:
        threading.Thread(target=sample, args=(os.getpid(), outputs), daemon=True).start()
    gate = threading.Event()
    mutex = threading.Lock()
    completed = []
    trash = []

    # Native commands are submitted to a two-place executor to bound memory
    # and disk. Peckish clients are launched together and use their own queue.
    def client(item):
        i = int(item["agent"])
        p = lab / "wt" / f"w{i:02}"
        fp = outputs / f"{i:02}.log"
        plan = json.loads((lab / "plans" / f"{i:02}.json").read_text())
        gate.wait()
        if shutil.disk_usage(lab).free < 11 * GIB:
            raise RuntimeError("Low disk headroom, pausing before another build")
        begin = time.perf_counter()
        with fp.open("wb") as out:
            proc = subprocess.run(
                ["/usr/bin/time", "-lp", *operation],
                cwd=p,
                env=env,
                stdout=out,
                stderr=out,
                check=False,
            )
        end = time.perf_counter()
        text = fp.read_text(errors="replace")
        path = p / "tmp/build/check/swift_test.log"
        if mode == "native" and path.exists():
            stream = path.read_text(errors="replace")
            shutil.copyfile(path, outputs / f"{i:02}-swift.log")
        else:
            stream = text
        result = parse(item, plan, mode, text, stream, proc.returncode)
        if args.sample and mode != "native" and not result["problems"]:
            try:
                record(
                    outputs,
                    home,
                    result["worker"],
                    i,
                    set(plan["buildTargets"]) if mode == "affected" else None,
                )
            except (OSError, ValueError) as error:
                print(f"Object inventory unavailable for job {i}: {error}", flush=True)
        result.update(
            launch_s=round(begin - start, 3),
            completion_s=round(end - start, 3),
            elapsed_s=round(end - begin, 3),
            free_gib=round(shutil.disk_usage(lab).free / GIB, 2),
        )
        with mutex:
            completed.append(result)
            with open(outputs / "progress.jsonl", "a") as f:
                print(json.dumps(result), file=f)
            print(
                f"{i:02} {mode} {result['completion_s']:.1f}s · {result['wall_s']}s in process · "
                f"{result['cpu_s']} CPU s · {result['tests']} tests · {result['problems'] or 'ok'}",
                flush=True,
            )
            if mode == "native":
                trash.append(cleaner.submit(clean_build, p))
        return result

    n = workers if mode == "native" else len(rows)
    with cf.ThreadPoolExecutor(1) as cleaner, cf.ThreadPoolExecutor(n) as pool:
        tasks = [pool.submit(client, item) for item in rows]
        start = time.perf_counter()
        gate.set()
        for task in cf.as_completed(tasks):
            task.result()
        for task in trash:
            task.result()
    for item in rows:
        verify(root_for(lab, int(item["agent"])), item)
    ordered = sorted(completed, key=lambda r: r["agent"])
    write_csv(outputs / "results.csv", ordered)
    summary = summarize(ordered)
    print(json.dumps(summary), flush=True)
    (outputs / "summary.json").write_text(json.dumps(summary, indent=2))
    return int(summary["failures"] > 0)


def summarize(rows):
    done = sorted([r["completion_s"] for r in rows])
    return dict(
        mode=rows[0]["mode"],
        requests=len(rows),
        failures=sum(bool(r["problems"]) for r in rows),
        wall_s=max(done),
        median_s=round(statistics.median(done), 3),
        p95_s=done[math.ceil(0.95 * len(rows)) - 1],
        cpu_s=round(sum(r["cpu_s"] for r in rows), 2),
        builds_s=round(sum(r["swiftpm_build_s"] for r in rows), 3),
        tests=sum(r["tests"] for r in rows),
        bundles=sum(r["bundles"] for r in rows),
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode", choices=["prepare", "native", "full", "affected"])
    ap.add_argument("lab", type=Path)
    ap.add_argument("--repo", type=Path)
    ap.add_argument(
        "--sample",
        action="store_true",
        help="Sample active processes and record post-build Peckish object identities",
    )
    ap.add_argument("--tag")
    ap.add_argument("--agents", help="Comma-separated subset, e.g. 1,2")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--jobs", type=int, default=7)
    ap.add_argument("--budget", type=int, default=14)
    args = ap.parse_args()
    lab = args.lab.resolve()
    if args.mode == "prepare":
        if not args.repo:
            ap.error("--repo is required to prepare the disposable checkout")
        prepare(lab, args.repo)
        return 0
    return run(lab, args)


if __name__ == "__main__":
    sys.exit(main())
