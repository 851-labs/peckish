#!/usr/bin/env python3
"""Audit the two layouts, control matches, local follow-ups and object observations."""

import argparse
import csv
import hashlib
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path

from check_rounds import check, number, read
from codevisor_changes import REVISION

if not __debug__:
    raise RuntimeError("Run the checks without -O.")


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def check_main(root, name):
    path = root / name
    meta = json.loads((path / "settings.json").read_text())
    assert set(meta) == {"native", "full", "affected"}
    for data in meta.values():
        cfg = data["settings"]
        assert cfg["layout"] == name and cfg["rounds"] == "abcd"
        assert cfg["agent_count"] == 20 and cfg["workers"] == 2
        assert cfg["revision"] == REVISION
        assert cfg["wave_width"] in ((2, 4) if name == "waves" else (20,))
    assert len({r["settings"]["wave_width"] for r in meta.values()}) == 1
    stats = check(path)
    failed = {
        (r["mode"], r["label"]): r for r in read(path / "attempts.csv") if r["problems"]
    }
    details = read(path / "failures.csv") if (path / "failures.csv").exists() else []
    assert len(details) == len(failed)
    for r in details:
        command = failed.pop((r["mode"], r["label"]))
        assert command["test_log_sha256"] == r["log_sha256"]
        assert command["status"] == r["exit_code"] and command["cpu_s"] == r["cpu_s"]
    assert not failed
    assert [{k: str(v) for k, v in r.items()} for r in stats] == read(
        path / "summary.csv"
    )
    source = {r["phase"]: r for r in stats if r["mode"] == "native"}
    comparisons = []
    for row in stats:
        if row["mode"] == "native":
            continue
        baseline = source[row["phase"]]
        record = {
            "layout": name,
            "phase": row["phase"],
            "peckish": row["mode"],
            "requests": row["requests"],
            "control_bundles": baseline["bundles"],
            "peckish_bundles": row["bundles"],
        }
        for key, label in [("elapsed_s", "wall"), ("cpu_s", "cpu")]:
            a, b = baseline[key], row[key]
            assert (a == "") == (b == "")
            record["control_" + label + "_s"] = a
            record["peckish_" + label + "_s"] = b
            record["saved_" + label + "_s"] = round(a - b, 5) if a != "" else ""
            record["saved_" + label + "_pct"] = row[label + "_saved_pct"]
        comparisons.append(record)
    coverage = {
        (r["mode"], r["round"], int(r["agent"])): r for r in read(path / "coverage.csv")
    }
    assert len(coverage) == 240 and {
        r["matches_native"] for r in coverage.values()
    } == {"yes"}
    return comparisons, coverage, meta["full"]["settings"]["tool_sha256"]


def check_local(root, name, reference, tool):
    path = root / name
    cfg = json.loads((path / "settings.json").read_text())
    assert cfg["revision"] == REVISION
    release = name == "local-direct"
    if release:
        assert cfg["tool_sha256"] == tool
    grouped = defaultdict(list)
    for r in read(path / "attempts.csv"):
        if r["wave"] == "prime":
            continue
        kind = r["wave"][:-1]
        assert kind in ("solo", "pair")
        assert r["mode"] in ("local", "native")
        assert abs(float(r["cpu_s"]) - float(r["user_s"]) - float(r["sys_s"])) < 0.001
        assert (
            abs(float(r["finish_s"]) - float(r["start_s"]) - float(r["elapsed_s"]))
            < 0.001
        )
        if r["mode"] == "local":
            assert r["tool_sha256"] == cfg["tool_sha256"]
            if release and kind == "solo":
                assert r["reason"] == "native full check" and not r["entries"]
        grouped[kind, r["mode"]].append(r)
        if r["problems"]:
            assert int(r["status"]) != 0
            continue
        ref = reference["native", r["round"], int(r["agent"])]
        assert r["test_event_sha256"] == ref["event_sha256"]
        assert r["witness"] == ref["witness"]
        for field in ("passed", "skipped"):
            assert r[field] == ref[field]
    assert len(grouped) == 4
    for row in read(path / "summary.csv"):
        key = (row["scenario"], row["mode"])
        rows = grouped.pop(key)
        wins = [r for r in rows if not r["problems"]]
        agents = {2} if key[0] == "solo" else {1, 2}
        assert {(r["round"], int(r["agent"])) for r in wins} == {
            (phase, i) for phase in "bcd" for i in agents
        }
        assert len(rows) == int(row["attempts"])
        assert len(wins) == int(row["requests"]) == 3 * len(agents)
        assert number(rows, "cpu_s") == float(row["cpu_s"])
        assert number(wins, "passed") == int(row["passed"])
        assert number(wins, "skipped") == int(row["skipped"])
        times = [
            max(float(r["finish_s"]) for r in rows if r["wave"] == wave)
            for wave in sorted({r["wave"] for r in rows})
        ]
        assert len(times) == 3
        assert round(sum(times), 3) == float(row["elapsed_s"])
        assert round(statistics.median(times), 3) == float(row["median_makespan_s"])
        assert statistics.median(float(r["swiftpm_build_s"]) for r in wins) == float(
            row["median_build_s"]
        )
    assert not grouped


def check_duplicate(path, reference, tool):
    info = json.loads((path / "summary.json").read_text())
    assert info["tool_sha256"] == tool
    assert info["objects_file_sha256"] == sha(path / "objects.csv")
    rows = read(path / "attempts.csv")
    assert len(rows) == 2 and rows[0]["worker"] == rows[1]["worker"]
    assert [r["waited_for_producer"] for r in rows] == ["False", "True"]
    assert float(rows[1]["start_s"]) < float(rows[0]["finish_s"])
    assert rows[1]["reason"] == "exact snapshot"
    case = reference[info["mode"], info["phase"], info["agent"]]
    for r in rows:
        assert not r["problems"] and r["tool_sha256"] == tool
        assert r["test_event_sha256"] == case["event_sha256"]
        assert r["witness"] == case["witness"]
    files = read(path / "objects.csv")
    assert len(files) == info["listed_objects"] == len({r["object"] for r in files})
    assert sum(int(r["bytes"]) for r in files) == info["bytes"]
    assert sum(r["project"] == "Codevisor" for r in files) == info["local_objects"]
    assert sum(r["same_ctime"] == "False" for r in files) == info["ctime_changes"]
    assert (
        sum(r["same_identity_size_mtime"] == "True" for r in files)
        == info["matching_identity"]
    )
    assert (
        sum(r["first_sha256"] == r["second_sha256"] for r in files)
        == info["matching_content"]
    )
    assert (
        sum(
            r["prior_identity_size_mtime"] == "True"
            and r["first_sha256"] == r["prior_sha256"]
            for r in files
        )
        == info["reused_from_prior"]
    )
    print("Checked duplicate probe", path.name, len(files), "linker inputs.")


def check_skips(path, reference, tool):
    prime = read(path / "prime.csv")
    assert len(prime) in (1, 2) and not prime[-1]["problems"]
    assert prime[-1]["test_event_sha256"] == reference["native", "b", 1]["event_sha256"]
    assert prime[-1]["tool_sha256"] == tool
    skips = read(path / "skips.csv")
    assert len(skips) == 9 and {(int(r["group"]), r["mode"]) for r in skips} == {
        (g, m) for g in (1, 2, 3) for m in ("native", "full", "affected")
    }
    for r in skips:
        assert r["recognized_native_skip"] == r["unchanged_log"] == "True"
        assert r["test_log_sha256"] == prime[-1]["test_log_sha256"]
        assert abs(float(r["cpu_s"]) - float(r["user_s"]) - float(r["sys_s"])) < 0.001
        assert float(r["elapsed_s"]) > 0
        if r["mode"] != "native":
            assert r["tool_sha256"] == tool


def check_mixed(path, reference, tool):
    info = json.loads((path / "settings.json").read_text())
    assert info["mode"] == "mixed" and info["successes"] == 8
    assert info["revision"] == REVISION and info["tool_sha256"] == tool
    rows = read(path / "attempts.csv")
    spans = read(path / "periods.csv")
    assert len(spans) == 4
    for interval in spans:
        pair = [r for r in rows if r["window"] == interval["window"]]
        assert len(pair) == int(interval["attempts"])
        assert number(pair, "cpu_s") == float(interval["cpu_s"])
        assert max(float(r["finish_s"]) for r in pair) == float(interval["elapsed_s"])
        wins = [r for r in pair if not r["problems"]]
        assert len(wins) == 2 and {r["location"] for r in wins} == {"local", "shared"}
        for r in wins:
            mode = "full" if r["location"] == "local" else "affected"
            baseline = reference[mode, r["round"], int(r["agent"])]
            assert r["witness"] == baseline["witness"]
            assert r["test_event_sha256"] == baseline["event_sha256"]
            assert r["tool_sha256"] == tool


def clean_waves(path):
    # A sensitivity check only. Exclude a complete matched interval
    # from *all* three arms if any of them had a retry there. Never try
    # subtracting an individual wall time from an overlapping interval.
    periods = read(path / "periods.csv")

    def key(r):
        return r["window"], r["round"]

    bad = {key(r) for r in periods if r["attempts"] != r["agents"]}
    records = []
    for name, phases in [("a", "a"), ("warm", "bcd"), ("all", "abcd")]:
        all_keys = {key(r) for r in periods if r["round"] in phases}
        keep = all_keys - bad
        if not keep:
            continue
        base = {}
        for mode in ("native", "full", "affected"):
            rows = [r for r in periods if r["mode"] == mode and key(r) in keep]
            assert len(rows) == len(keep) == len({key(r) for r in rows})
            record = {
                "scope": name,
                "mode": mode,
                "excluded_intervals": len(all_keys) - len(keep),
                "retained_intervals": len(keep),
                "requests": int(number(rows, "agents")),
            }
            for field in ("elapsed_s", "cpu_s"):
                total = number(rows, field)
                if mode == "native":
                    base[field] = total
                record[field] = total
                record[field + "_saved_pct"] = round(100 * (1 - total / base[field]), 2)
            records.append(record)
    return records


def serial_times(path):
    # Durations in the upstream Swift Testing output. These are reported
    # separately. Do not subtract them from overlapping machine intervals.
    times = read(path / "invocations.csv")
    cases = read(path / "coverage.csv")
    records = []
    for mode in ("native", "full", "affected"):
        for label, phases in [("a", "a"), ("warm", "bcd"), ("all", "abcd")]:
            expected = {
                (r["round"], r["agent"])
                for r in cases
                if r["mode"] == mode
                and r["round"] in phases
                and "CodevisorCoreMacTests" in r["selected_bundles"].split("|")
            }
            items = [
                r
                for r in times
                if r["mode"] == mode
                and r["round"] in phases
                and r["bundle"] == "CodevisorCoreMacTests"
                and r["anchor"] == "ControlLeaseTests"
            ]
            assert {(r["round"], r["agent"]) for r in items} == expected
            if not items:
                continue
            assert len(items) == len(expected)
            values = sorted(float(r["runner_duration_s"]) for r in items)
            records.append(
                {
                    "mode": mode,
                    "phase": label,
                    "invocations": len(values),
                    "median_s": round(statistics.median(values), 4),
                    "p95_s": values[math.ceil(0.95 * len(values)) - 1],
                    "max_s": max(values),
                    "over_10_s": sum(v > 10 for v in values),
                    "over_60_s": sum(v > 60 for v in values),
                }
            )
    return records


def agents(path):
    # Pair by changed input and revision. Include the CPU cost of failed
    # attempts. Request latency already includes any preceding attempts.
    rows = read(path / "attempts.csv")
    data = []
    for i in range(1, 21):
        cases = [r for r in rows if int(r["agent"]) == i]
        record = {"agent": i, "module": cases[0]["module"]}
        for mode in ("native", "full", "affected"):
            edits = [r for r in cases if r["mode"] == mode]
            successful = [r for r in edits if not r["problems"]]
            assert len(successful) == 4
            record[mode + "_attempts"] = len(edits)
            record[mode + "_bundles_per_edit"] = int(successful[0]["bundles"])
            for scope, batch in [("cold", "a"), ("warm", "bcd")]:
                selected = [r for r in edits if r["round"] in batch]
                ok = [r for r in selected if not r["problems"]]
                total = number(selected, "cpu_s")
                record[mode + "_" + scope + "_cpu_s"] = total
                record[mode + "_" + scope + "_median_swift_build_s"] = (
                    statistics.median(float(r["swiftpm_build_s"]) for r in ok)
                )
                record[mode + "_" + scope + "_median_response_s"] = statistics.median(
                    float(r["queue_and_run_s"]) for r in ok
                )
                if mode != "native":
                    record[mode + "_" + scope + "_cpu_saved_s"] = round(
                        record["native_" + scope + "_cpu_s"] - total, 2
                    )
            if edits[0]["layout"] == "stream":
                record[mode + "_time_to_last_result_s"] = max(
                    float(r["finish_s"]) for r in edits
                )
        data.append(record)
    return data


def compare_table(out, rows, save):
    if save:
        with out.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    assert read(out) == [{k: str(v) for k, v in row.items()} for row in rows]


def check_retry(path, reference, tool):
    info = json.loads((path / "summary.json").read_text())
    assert info["tool_sha256"] == tool
    rows = read(path / "attempts.csv")
    assert len(rows) in (2, 3)
    assert len({r["worker"] for r in rows}) == 1
    assert len({r["source_sha256"] for r in rows}) == 1
    assert {r["test_sha256"] for r in rows} == {sha(path / "test.swift.txt")}
    assert all(r["status"] == "1" and r["problems"] for r in rows[:-1])
    assert all(
        r["tool_sha256"] == tool and r["native_build_ok"] == "True" for r in rows
    )
    assert all(r["reason"] == "private retry" for r in rows[1:])
    assert len(read(path / "failures.csv")) == len(rows) - 1
    assert not rows[-1]["problems"] and rows[-1]["status"] == "0"
    ref = reference["full", info["phase"], info["agent"]]
    assert rows[-1]["test_event_sha256"] == ref["event_sha256"]
    objects = read(path / "objects.csv")
    assert len(objects) == info["listed_objects"]
    assert (
        sum(r["same_identity_size_mtime"] == "True" for r in objects)
        == info["same_identity_size_mtime"]
    )
    features = [r for r in objects if r["failed_run_digest"]]
    assert len(features) == info["feature_hash_matches"] == 2
    assert all(r["failed_run_digest"] == r["retry_digest"] for r in features)
    print("Verified private retry, matching input hashes and both feature objects.")


def study(root, save=False, executable=None):
    waves, reference, tool = check_main(root, "waves")
    stream, second, second_tool = check_main(root, "stream")
    assert tool == second_tool and reference == second
    for name in ("inputs.csv", "plans.csv"):
        assert sha(root / "waves" / name) == sha(root / "stream" / name)
    if executable is not None:
        assert sha(executable) == tool, "Specify the actual measured executable."
    for name in ("local-fixed", "local-auto", "local-direct"):
        if name != "local-direct" and not (root / name).is_dir():
            # Archived development executables are not needed to reproduce
            # the measurements for the current executable.
            continue
        check_local(root, name, reference, tool)
    check_skips(root / "unchanged", reference, tool)
    check_mixed(root / "mixed", reference, tool)
    check_duplicate(root / "duplicate", reference, tool)
    check_retry(root / "retry", reference, tool)
    for path in sorted(root.glob("duplicate-*")):
        check_duplicate(path, reference, tool)
    compare_table(root / "comparison.csv", waves + stream, save)
    compare_table(
        root / "waves" / "without-retries.csv", clean_waves(root / "waves"), save
    )
    for name in ("waves", "stream"):
        compare_table(root / name / "agents.csv", agents(root / name), save)
        compare_table(root / name / "serial-tests.csv", serial_times(root / name), save)
    print("All 480 main requests, both layouts, local checks and savings agree.")
    print("Measured binary SHA-256", tool)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--save", action="store_true")
    parser.add_argument("--executable", type=Path)
    args = parser.parse_args()
    study(args.directory, args.save, args.executable)
