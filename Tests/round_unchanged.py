#!/usr/bin/env python3
"""Measure repeated no-change checks after a real, successful warm Codevisor run."""

import argparse
import re
import subprocess
import time
from pathlib import Path

from codevisor_bench import MARKER, TOOL, digest, root_for, verify, write_csv
from codevisor_changes import REVISION
from round_bench import clear_receipts, state_exists
from round_evidence import read_json, validate_raw
from round_run import COMMANDS, attempt, env_for, print_result
from round_workload import get


def unchanged(lab, tag, dest):
    assert (lab / MARKER).read_text().strip() == REVISION and re.fullmatch(
        "[a-z0-9_-]+", tag
    )
    folder = lab / "round-runs" / tag
    folder.mkdir()
    work = root_for(lab, 1)
    assert state_exists(work)
    item = get(lab)["b", 1]
    verify(work, item)
    plan = read_json(lab / "plans/01.json")
    clear_receipts(work)
    started = time.monotonic()
    priming = []
    for n in (1, 2):
        row = attempt(work, folder, "local", item, plan, f"prime-{n}", started, n)
        print_result(row)
        priming.append(row)
        if not row["problems"]:
            break
        assert row["status"] and row["native_build_ok"]
        verify(work, item)
        clear_receipts(work)
    assert not row["problems"] and row["reason"] == "native full check"
    validate_raw(folder, item, row, plan)
    log = work / "tmp/build/check/swift_test.log"

    def witness():
        st = log.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns, digest(log)

    fresh = witness()
    env = env_for(folder)
    env.pop("PECKISH_JOBS", None)
    rows = []
    # Rotate the order within triplets, without deleting native receipts.
    modes = ["native", "full", "affected"]
    for r in range(3):
        for mode in modes[r:] + modes[:r]:
            path = folder / f"skip-{r}-{mode}.log"
            verify(work, item)
            with path.open("xb") as out:
                before = time.monotonic()
                done = subprocess.run(
                    ["/usr/bin/time", "-lp", *COMMANDS[mode]],
                    cwd=work,
                    env=env,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
                elapsed = time.monotonic() - before
            text = path.read_text(errors="replace")
            times = dict(
                re.findall(
                    r"^(real|user|sys)\s+([0-9]+(?:\.[0-9]+)?)\s*$", text, re.MULTILINE
                )
            )
            recognized = (
                "planner skipped swift:test" in text
                if mode != "native"
                else bool(
                    re.search(
                        r"swift:test\s+skipped: passed on these inputs before", text
                    )
                )
            )
            assert (
                done.returncode == 0 and recognized and "Build complete!" not in text
            ), text[-1200:]
            assert "Worker acquired" not in text and witness() == fresh
            assert not list(folder.glob("pool/v1/*/worker-*/codevisor/workspace"))
            verify(work, item)
            record = {
                "group": r + 1,
                "mode": mode,
                "elapsed_s": round(elapsed, 5),
                "wall_s": float(times["real"]),
                "user_s": float(times["user"]),
                "sys_s": float(times["sys"]),
                "cpu_s": round(float(times["user"]) + float(times["sys"]), 2),
                "recognized_native_skip": recognized,
                "unchanged_log": witness() == fresh,
                "test_log_sha256": fresh[-1],
                "command_log_sha256": digest(path),
                "tool_sha256": digest(TOOL) if mode != "native" else "",
            }
            rows.append(record)
            print(
                record["group"], mode, record["elapsed_s"], record["cpu_s"], flush=True
            )
    dest.mkdir(parents=True)
    write_csv(dest / "prime.csv", priming)
    write_csv(dest / "skips.csv", rows)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("lab", type=Path)
    ap.add_argument("tag")
    ap.add_argument("output", type=Path)
    args = ap.parse_args()
    unchanged(args.lab.resolve(), args.tag, args.output)
