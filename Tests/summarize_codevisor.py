#!/usr/bin/env python3
"""Audit the three timed batches and export path-independent tables."""

import argparse
import csv
import json
import re
import shutil
import statistics
from pathlib import Path

from codevisor_timeline import timeline
from object_evidence import evaluate
from verify_codevisor import verify

if not __debug__:
    raise RuntimeError("Do not use -O for evidence checks.")


def table(file, rows):
    with file.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def readrows(p):
    with p.open() as f:
        return list(csv.DictReader(f))


def duration(command, style):
    m = re.search("✓ +" + re.escape(command) + r"\s+([0-9.]+)s", style)
    return float(m[1]) if m else ""


def peak(samples, name):
    return max((int(r[name]) for r in samples), default="")


def calculate(lab, out, tags):
    out.mkdir(exist_ok=True, parents=True)
    workflow = readrows(lab / "workload.csv")
    evidence = verify(
        lab,
        tags["native"],
        [("full", tags["full"]), ("affected", tags["affected"])],
        out / "coverage.csv",
    )
    coverage = {(e["mode"], e["agent"]): e for e in evidence}
    assert len(coverage) == 60
    personal = []
    overview = []
    configs = {}
    network = set()
    for mode, tag in tags.items():
        root = lab / "batches" / tag
        config = json.loads((root / "settings.json").read_text())
        assert config["mode"] == mode
        raw = json.loads((root / "summary.json").read_text())
        assert raw["requests"] == 20 and raw["failures"] == 0, raw
        if mode == "native":
            config["jobs"] = "Codevisor default"
            config["budget"] = "No Peckish budget"
            config.pop("executable_sha256", None)
        else:
            config["command"][0] = "peckish"
        configs[mode] = config
        runs = [json.loads(line) for line in (root / "progress.jsonl").read_text().splitlines()]
        assert sorted(r["agent"] for r in runs) == list(range(1, 21))
        if mode != "native":
            inventories = evaluate(root, runs, out / (mode + "-objects.csv"))
            if len(inventories) < 20:
                print(f"Available {mode} object observations {len(inventories)} of 20")
        positions = {
            r["agent"]: position + 1
            for position, r in enumerate(sorted(runs, key=lambda v: v["completion_s"]))
        }
        for row in sorted(runs, key=lambda v: v["agent"]):
            i = row["agent"]
            proof = coverage[(mode, i)]
            case = workflow[i - 1]
            assert row["witness"] == case["witness"]
            assert row["module"] == case["module"]
            assert proof["passed"] + proof["skipped"] == row["tests"]
            assert row["bundles"] == proof["bundles"]
            assert not row["problems"] and not row["status"]
            assert all(val for k, val in row.items() if k.endswith("_ok"))
            network.add(row["network_hash"])
            f = root / (f"{i:02}-swift.log" if mode == "native" else f"{i:02}.log")
            log = f.read_text(errors="replace")
            build = re.findall(r"Build complete! \(([0-9.]+) sec", log)
            assert len(build) == 1 and float(build[0]) == row["swiftpm_build_s"]
            serial = re.findall(
                r"Test run with 51 tests in 5 suites passed after ([0-9.]+) seconds?", log
            )
            style = (root / f"{i:02}.log").read_text(errors="replace")

            acquired = row["launch_s"]
            if mode != "native":
                marker = re.search(r"Worker acquired · worker-(\d+) · (\d+) ms since launch", style)
                assert marker and marker[1] == row["worker"]
                acquired += int(marker[2]) / 1000
            active = row["completion_s"] - acquired
            assert active > 0

            personal.append(
                dict(
                    mode=mode,
                    agent=i,
                    module=row["module"],
                    feature=case["feature"],
                    completion_rank=positions[i],
                    completion_s=row["completion_s"],
                    launch_s=row["launch_s"],
                    worker_start_s=round(acquired, 3),
                    time_on_worker_s=round(active, 3),
                    wall_inside_command_s=row["wall_s"],
                    user_s=row["user_s"],
                    sys_s=row["sys_s"],
                    cpu_s=row["cpu_s"],
                    swiftpm_build_s=row["swiftpm_build_s"],
                    format_s=duration("swift:format:check", style),
                    lint_s=duration("swift:lint", style),
                    coremac_serial_group_s=serial[-1] if serial else "",
                    swift_stall_retries=log.count("swift:test stalled, retrying once"),
                    worker=row["worker"],
                    state=row["origin"] or "cold",
                    setup_ms=row["setup_ms"],
                    test_bundles=proof["bundles"],
                    passed=proof["passed"],
                    skipped=proof["skipped"],
                    verified_witness=row["witness"],
                    matched_control=proof["matched_control"],
                    net_hash=row["network_hash"],
                )
            )
        subset = [r for r in personal if r["mode"] == mode]
        times = [r["completion_s"] for r in subset]
        wall = max(times)
        cpu = round(sum(r["cpu_s"] for r in subset), 2)
        assert wall == raw["wall_s"] and cpu == raw["cpu_s"]
        samples = readrows(root / "sampling.csv") if (root / "sampling.csv").exists() else []
        overview.append(
            dict(
                mode=mode,
                requests=len(runs),
                completed=sum(r["status"] == 0 for r in runs),
                batch_wall_s=wall,
                median_completion_s=round(statistics.median(times), 3),
                p95_completion_s=sorted(times)[18],
                first_completion_s=min(times),
                median_worker_start_s=round(
                    statistics.median(r["worker_start_s"] for r in subset), 3
                ),
                median_on_worker_s=round(
                    statistics.median(r["time_on_worker_s"] for r in subset), 3
                ),
                total_cpu_s=cpu,
                mean_busy_cores=round(cpu / wall, 3),
                swiftpm_build_sum_s=round(sum(r["swiftpm_build_s"] for r in subset), 2),
                test_bundles=sum(r["test_bundles"] for r in subset),
                passed=sum(r["passed"] for r in subset),
                skipped=sum(r["skipped"] for r in subset),
                cold=sum(r["state"] == "cold" for r in subset),
                incremental=sum(r["state"] == "incremental" for r in subset),
                peak_frontends_sampled=peak(samples, "swift_frontends"),
                peak_helpers_sampled=peak(samples, "test_helpers"),
                first_sample_s=samples[0]["seconds"] if samples else "",
                samples=len(samples),
                stall_retries=sum(r["swift_stall_retries"] for r in subset),
            )
        )
        if samples:
            shutil.copyfile(root / "sampling.csv", out / (mode + "-sampling.csv"))
    assert len(network) == 1 and "" not in network
    assert configs["full"]["executable_sha256"] == configs["affected"]["executable_sha256"]
    for k in ["node", "swift", "xcode", "bun", "revision"]:
        assert len({config[k] for config in configs.values()}) == 1
    original = overview[0]
    for result in overview:
        for key, metric in [("wall", "batch_wall_s"), ("cpu", "total_cpu_s")]:
            result[f"{key}_saved_s"] = round(original[metric] - result[metric], 3)
            result[f"{key}_saved_pct"] = round(100 * (1 - result[metric] / original[metric]), 2)
        result["speedup"] = round(original["batch_wall_s"] / result["batch_wall_s"], 3)
        print(json.dumps(result))
    assert overview[0]["passed"] == overview[1]["passed"]
    assert overview[0]["skipped"] == overview[1]["skipped"]
    table(out / "batches.csv", overview)
    table(out / "agents.csv", personal)
    timeline(out / "timeline.svg", overview, personal)
    shutil.copyfile(lab / "workload.csv", out / "workload.csv")
    (out / "settings.json").write_text(json.dumps(configs, indent=2) + "\n")
    return overview, personal, evidence


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("lab", type=Path)
    ap.add_argument("output", type=Path)
    for k in ["native", "full", "affected"]:
        ap.add_argument("--" + k, default=k)
    args = ap.parse_args()
    calculate(args.lab, args.output, {k: getattr(args, k) for k in ["native", "full", "affected"]})
