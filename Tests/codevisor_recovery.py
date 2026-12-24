#!/usr/bin/env python3
"""Preserve and cost every attempt in a batch with an explicitly resubmitted client."""

import argparse
import csv
import json
import re
import statistics
from pathlib import Path

from codevisor_bench import write_csv
from object_evidence import evaluate
from verify_codevisor import count, events, fingerprint, read

if not __debug__:
    raise RuntimeError("Do not disable validation.")


def results(lab, tag, native, output):
    folder = lab / "batches" / tag
    config = json.loads((folder / "settings.json").read_text())
    mode = config["mode"]
    summary = json.loads((folder / "summary.json").read_text())
    assert mode in ("full", "affected") and summary["failures"] > 0
    with (lab / "workload.csv").open() as file:
        cases = list(csv.DictReader(file))
    runs = [json.loads(line) for line in (folder / "progress.jsonl").read_text().splitlines()]
    assert sorted(r["agent"] for r in runs) == list(range(1, 21))
    assert round(sum(r["cpu_s"] for r in runs), 2) == summary["cpu_s"]
    assert max(r["completion_s"] for r in runs) == summary["wall_s"]
    expected_hashes = {
        json.loads(line)["network_hash"]
        for line in (lab / "batches" / native / "progress.jsonl").read_text().splitlines()
    }
    assert len(expected_hashes) == 1
    rows = []
    completed = []
    for first in runs:
        i = first["agent"]
        case = cases[i - 1]
        assert int(case["agent"]) == i
        expected = read(lab, native, i, "native")
        if mode == "affected":
            selection = json.loads((lab / "plans" / f"{i:02}.json").read_text())["tests"]
            expected = {k: v for k, v in expected.items() if k[0] in selection}
        tries = [(folder, first)]
        if first["problems"]:
            retry = folder / "retry" / f"{i:02}"
            res = json.loads((retry / "result.json").read_text())
            assert res["agent"] == i and res["launch_s"] >= first["completion_s"]
            tries.append((retry, res))
        for attempt, (src, record) in enumerate(tries, 1):
            assert record["mode"] == mode and record["module"] == case["module"]
            assert record["witness"] == case["witness"]
            assert record["network_hash"] in expected_hashes
            assert record["native_build_ok"] and record["style_ok"] and record["time_ok"]
            log = (src / f"{i:02}.log").read_text(errors="replace")
            ok = record["status"] == 0 and not record["problems"]
            passed = skipped = sig = ""
            issue = ""
            if ok:
                actual = events(log)
                assert actual == expected
                completed.append(dict(record, resubmitted=attempt > 1))
                passed, skipped = count(actual)
                sig = fingerprint(actual)
                assert passed + skipped == record["tests"]
            else:
                assert attempt == 1 and len(tries) == 2
                errors = re.findall(r"recorded an issue at ([^\n]+)", log)
                issue = " | ".join(errors) if errors else record["problems"]
                issue = issue.replace(str(lab), "<benchmark>")
            rows.append(
                dict(
                    batch=tag,
                    mode=mode,
                    agent=i,
                    module=case["module"],
                    attempt=attempt,
                    exit=record["status"],
                    issue=issue,
                    submitted_s=record["launch_s"],
                    completion_s=record["completion_s"],
                    cpu_s=record["cpu_s"],
                    user_s=record["user_s"],
                    sys_s=record["sys_s"],
                    swiftpm_build_s=record["swiftpm_build_s"],
                    worker=record["worker"],
                    state=record["origin"],
                    verified_bundles=record["bundles"] if ok else "",
                    verified_passed=passed,
                    verified_skipped=skipped,
                    matched_expected=ok,
                    test_event_digest=sig,
                    witness=record["witness"],
                    net_hash=record["network_hash"],
                )
            )
    assert len(rows) == 20 + summary["failures"]
    successes = [r for r in rows if r["matched_expected"]]
    assert sorted(r["agent"] for r in successes) == list(range(1, 21))
    elapsed = sorted(r["completion_s"] for r in successes)
    assert max(elapsed) == max(r["completion_s"] for r in rows)
    stock = json.loads((lab / "batches" / native / "summary.json").read_text())
    cpu = round(sum(r["cpu_s"] for r in rows), 2)
    totals = dict(
        batch=tag,
        mode=mode,
        requests=20,
        attempts=len(rows),
        failed_first_attempts=summary["failures"],
        verified=len(successes),
        batch_wall_s=max(elapsed),
        total_cpu_s=cpu,
        median_completion_s=round(statistics.median(elapsed), 3),
        p95_completion_s=elapsed[18],
        first_completion_s=elapsed[0],
        cpu_saved_pct=round(100 * (1 - cpu / stock["cpu_s"]), 2),
        wall_saved_pct=round(100 * (1 - max(elapsed) / stock["wall_s"]), 2),
        speedup=round(stock["wall_s"] / max(elapsed), 3),
        verified_bundles=sum(r["verified_bundles"] for r in successes),
        verified_passed=sum(r["verified_passed"] for r in successes),
        verified_skipped=sum(r["verified_skipped"] for r in successes),
        cold=sum(r["state"] == "cold" for r in rows),
        incremental=sum(r["state"] == "incremental" for r in rows),
        binary_sha256=config["executable_sha256"],
    )
    output.mkdir(exist_ok=True, parents=True)
    write_csv(output / f"{tag}-attempts.csv", sorted(rows, key=lambda r: r["completion_s"]))
    write_csv(output / f"{tag}-recovery.csv", [totals])
    inventories = evaluate(folder, completed, output / f"{tag}-recovery-objects.csv")
    print(f"Object inventories from successful attempts {len(inventories)}/20")
    print(json.dumps(totals))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("lab", type=Path)
    cli.add_argument("tag")
    cli.add_argument("output", type=Path)
    cli.add_argument("--native", default="native")
    args = cli.parse_args()
    assert re.fullmatch("[a-zA-Z0-9_-]+", args.tag)
    results(args.lab.resolve(), args.tag, args.native, args.output.resolve())
