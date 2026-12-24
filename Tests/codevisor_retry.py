#!/usr/bin/env python3
"""Submit one failed Peckish worktree again to its original, still running pool.

Both commands count towards cost. A failure remains a failure in the original
logs and never becomes a pristine batch in summarize_codevisor.py.
"""

import argparse
import csv
import json
import os
import statistics
import subprocess
import time
from pathlib import Path

from codevisor_bench import MARKER, REVISION, TOOL, digest, parse, root_for, verify
from object_evidence import record

if not __debug__:
    raise RuntimeError("Do not disable evidence checks.")


def retry(lab, tag, i):
    assert (lab / MARKER).read_text().strip() == REVISION
    dest = lab / "batches" / tag
    assert dest.resolve().parent == lab / "batches"
    config = json.loads((dest / "settings.json").read_text())
    mode = config["mode"]
    assert mode in ("full", "affected") and digest(TOOL) == config["executable_sha256"]
    jobs = list(map(json.loads, (dest / "progress.jsonl").read_text().splitlines()))
    (bad,) = [r for r in jobs if r["agent"] == i]
    assert bad["problems"] and bad["status"] != 0
    # Estimate the original batch clock from several original log-close times.
    # Only used for a retry launched by a separate process. The original
    # executions continue to use the controller's monotonic timer.
    times = [(dest / f"{r['agent']:02}.log").stat().st_mtime - r["completion_s"] for r in jobs]
    start = statistics.median(times)
    assert abs(config["start"] - start) < 5
    home = lab / "pool" / tag
    assert home.is_dir()
    out = dest / "retry" / f"{i:02}"
    out.mkdir(parents=True, exist_ok=False)
    p = root_for(lab, i)
    with (lab / "workload.csv").open() as f:
        item = list(csv.DictReader(f))[i - 1]
    verify(p, item)
    plan = json.loads((lab / "plans" / f"{i:02}.json").read_text())
    check = p / "tmp/build/check"
    if check.exists():
        assert check.resolve() == check
        check.rename(out / "prior-check")
    env = dict(
        os.environ,
        PECKISH_HOME=str(home),
        PECKISH_BUDGET=str(config["budget"]),
        PECKISH_WORKERS=str(config["workers"]),
        PECKISH_JOBS=str(config["jobs"]),
    )
    command = [TOOL, "codevisor"] + (["--full"] if mode == "full" else [])
    fp = out / f"{i:02}.log"
    begin = time.time()
    print("Resubmit", tag, i, round(begin - start, 2), "s", flush=True)
    with fp.open("wb") as log:
        proc = subprocess.run(
            ["/usr/bin/time", "-lp", *command], cwd=p, env=env, stdout=log, stderr=log, check=False
        )
    end = time.time()
    text = fp.read_text(errors="replace")
    result = parse(item, plan, mode, text, text, proc.returncode)
    result.update(
        launch_s=round(begin - start, 3),
        completion_s=round(end - start, 3),
        elapsed_s=round(end - begin, 3),
    )
    (out / "result.json").write_text(json.dumps(result, indent=2))
    print(result, flush=True)
    verify(p, item)
    assert not result["problems"]
    record(
        out, home, result["worker"], i, set(plan["buildTargets"]) if mode == "affected" else None
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("lab", type=Path)
    ap.add_argument("tag")
    ap.add_argument("agent", type=int, choices=range(1, 21))
    args = ap.parse_args()
    retry(args.lab.resolve(), args.tag, args.agent)
