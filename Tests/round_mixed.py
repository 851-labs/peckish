#!/usr/bin/env python3
"""Exercise automatic placement with simultaneous local and pooled Codevisor clients."""

import argparse
import concurrent.futures as cf
import json
import re
import time
from pathlib import Path

from codevisor_bench import MARKER, TOOL, digest, verify, write_csv
from codevisor_changes import REVISION
from round_bench import clear_receipts, power, safe_to_run, state_exists
from round_evidence import read_json, save_test_times, validate_raw
from round_run import attempt, print_result
from round_workload import get, install


def mixed(lab, tag, out):
    assert (lab / MARKER).read_text().strip() == REVISION and re.fullmatch(
        "[a-z0-9_-]+", tag
    )
    items = get(lab)
    scratch = lab / "round-runs" / tag
    scratch.mkdir()
    # This small affected-target probe needs one additional shared build.
    safe_to_run(lab, 10)
    rows = []
    periods = []
    info = {
        "revision": REVISION,
        "mode": "mixed",
        "tag": tag,
        "tool_sha256": digest(TOOL),
        "power": power(),
        "start": time.time(),
    }
    (scratch / "settings.json").write_text(json.dumps(info, indent=2) + "\n")
    groups = [
        [(1, "c", "local"), (20, "a", "affected")],
        [(2, "c", "local"), (17, "a", "affected")],
        [(1, "b", "local"), (20, "b", "affected")],
        [(2, "b", "local"), (17, "b", "affected")],
    ]
    for number, group in enumerate(groups, 1):
        requests = []
        for i, phase, mode in group:
            item = items[phase, i]
            work = install(lab, item)
            assert state_exists(work) == (mode == "local")
            clear_receipts(work)
            plan = read_json(lab / "plans" / f"{i:02}.json")
            label = f"{number}-{phase}-{i:02}"
            requests.append((work, mode, item, plan, label))

        def run(args):
            req, origin, window = args
            work, mode, item, plan, label = req
            batch = []
            for n in (1, 2, 3):
                r = attempt(
                    work, scratch, mode, item, plan, f"{label}-try{n}", origin, n
                )
                print_result(r)
                r["window"] = window
                batch.append(r)
                verify(work, item)
                if not r["problems"]:
                    assert state_exists(work) == (mode == "local")
                    break
                if not r["status"] or not r["native_build_ok"]:
                    break
                clear_receipts(work)
            return batch

        with cf.ThreadPoolExecutor(2) as pool:
            start = time.monotonic()
            pairs = list(pool.map(run, [(req, start, number) for req in requests]))
        results = [r for batch in pairs for r in batch]
        rows.extend(results)
        write_csv(scratch / "attempts.csv", rows)
        assert all(not b[-1]["problems"] for b in pairs)
        periods.append(
            {
                "window": number,
                "attempts": len(results),
                "elapsed_s": max(r["finish_s"] for r in results),
                "cpu_s": round(sum(r["cpu_s"] for r in results), 2),
            }
        )
        write_csv(scratch / "periods.csv", periods)
    for r in rows:
        i = r["agent"]
        validate_raw(
            scratch, items[r["round"], i], r, read_json(lab / "plans" / f"{i:02}.json")
        )
    assert digest(TOOL) == info["tool_sha256"]
    info["end"] = time.time()
    info["power_end"] = power()
    info["successes"] = sum(not r["problems"] for r in rows)
    assert info["successes"] == 8
    (scratch / "complete.json").write_text(json.dumps(info, indent=2) + "\n")
    out.mkdir(parents=True)
    write_csv(out / "attempts.csv", rows)
    save_test_times(scratch, rows, out)
    write_csv(out / "periods.csv", periods)
    (out / "settings.json").write_text(json.dumps(info, indent=2) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("lab", type=Path)
    p.add_argument("tag")
    p.add_argument("output", type=Path)
    args = p.parse_args()
    mixed(args.lab.resolve(), args.tag, args.output)
