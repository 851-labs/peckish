#!/usr/bin/env python3
"""Audit the completed measurements, including partial runs, without building anything."""

import csv
import hashlib
import json
import math
from pathlib import Path

from codevisor_changes import REVISION

BASE = Path(__file__).resolve().parents[1] / "Results"
ROUNDS = BASE / "rounds"
DEV = ROUNDS / "development"


def rows(path):
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def close(x, y, tolerance=0.001):
    assert math.isclose(float(x), float(y), rel_tol=0, abs_tol=tolerance), (x, y)


def check_original():
    agents = rows(BASE / "agents.csv")
    events = rows(BASE / "coverage.csv")
    batches = {r["mode"]: r for r in rows(BASE / "batches.csv")}
    assert set(batches) == {"native", "full", "affected"}
    assert len(agents) == len(events) == 60
    fingerprints = {(r["mode"], r["agent"]): r for r in events}
    assert len(fingerprints) == len(events)
    for mode, batch in batches.items():
        selected = [r for r in agents if r["mode"] == mode]
        assert len(selected) == int(batch["completed"]) == int(batch["requests"]) == 20
        assert {int(r["agent"]) for r in selected} == set(range(1, 21))
        close(
            max(float(r["completion_s"]) for r in selected), batch["batch_wall_s"], 0.01
        )
        close(sum(float(r["cpu_s"]) for r in selected), batch["total_cpu_s"], 0.02)
        for field in ("passed", "skipped", "test_bundles"):
            assert sum(int(r[field]) for r in selected) == int(batch[field])
        for r in selected:
            event = fingerprints[mode, r["agent"]]
            assert r["passed"] == event["passed"] and r["skipped"] == event["skipped"]
            assert r["test_bundles"] == event["bundles"]
            assert event["matched_control"] == "True"
            if mode == "full":
                control = fingerprints["native", r["agent"]]
                assert event["test_event_digest"] == control["test_event_digest"]
            close(float(r["user_s"]) + float(r["sys_s"]), r["cpu_s"])
        if mode != "native":
            for value, pct in (
                ("batch_wall_s", "wall_saved_pct"),
                ("total_cpu_s", "cpu_saved_pct"),
            ):
                saving = 100 * (
                    1 - float(batch[value]) / float(batches["native"][value])
                )
                close(saving, batch[pct], 0.006)
    print("Earlier one-round trial verified across 60 requests.")


def check_partial():
    inputs = rows(ROUNDS / "inputs.csv")
    cases = {(r["agent"], r["round"]): r for r in inputs}
    manifest = hashlib.sha256((ROUNDS / "inputs.csv").read_bytes()).hexdigest()
    assert len(cases) == len(inputs) == 80
    for key in ("source_sha256", "test_sha256"):
        assert len({r[key] for r in inputs}) == 80
    plans = rows(ROUNDS / "plans.csv")
    assert len(plans) == 20 and sum(len(p["targets"].split("|")) for p in plans) == 122
    reference = {}
    for folder, successes, attempts in [
        ("stock-four", 48, 50),
        ("early-full", 36, 37),
        ("retry-fixed/full", 32, 32),
        ("native-pair", 4, 4),
    ]:
        path = DEV / folder
        cfg = json.loads((path / "settings.json").read_text())
        assert cfg["revision"] == REVISION and cfg["source_manifest_sha256"] == manifest
        commands = rows(path / "attempts.csv")
        periods = rows(path / "periods.csv")
        assert len(commands) == attempts
        seen = set()
        for row in commands:
            key = row["agent"], row["round"]
            case = cases[key]
            assert row["mode"] == cfg["mode"]
            assert all(
                row[k] == case[k] for k in ("module", "source_sha256", "test_sha256")
            )
            close(float(row["user_s"]) + float(row["sys_s"]), row["cpu_s"])
            close(float(row["finish_s"]) - float(row["start_s"]), row["elapsed_s"])
            if row["mode"] == "native":
                assert not row["tool_sha256"]
            else:
                assert row["tool_sha256"] == cfg["tool_sha256"]
            if row["problems"]:
                assert int(row["status"]) != 0
                continue
            assert key not in seen and row["status"] == "0"
            seen.add(key)
            assert row["witness"] == case["witness"]
            assert (row["passed"], row["skipped"], row["bundles"]) == (
                "5336",
                "13",
                "22",
            )
            if folder == "stock-four":
                reference[key] = row["test_event_sha256"]
            else:
                assert reference[key] == row["test_event_sha256"]
        assert len(seen) == successes
        assert sum(int(p["attempts"]) for p in periods) == attempts
        assert sum(int(p["agents"]) for p in periods) == successes
        for p in periods:
            subset = [
                r
                for r in commands
                if (r["window"], r["round"]) == (p["window"], p["round"])
            ]
            assert len(subset) == int(p["attempts"])
            assert (
                sum(not r["problems"] for r in subset)
                == cfg["wave_width"]
                == int(p["agents"])
            )
            close(sum(float(r["cpu_s"]) for r in subset), p["cpu_s"])
            close(max(float(r["finish_s"]) for r in subset), p["elapsed_s"])
        if folder == "retry-fixed/full":
            assert sum(int(r["evictions"]) for r in commands) == 13
        print(
            f"{folder} verified with {successes} successful requests in {attempts} attempts."
        )
    return reference


def check_local(reference):
    for root in [DEV, DEV / "retry-fixed"]:
        data = rows(root / "local-direct/attempts.csv")
        for summary in rows(root / "local-direct/summary.csv"):
            group = [
                r
                for r in data
                if r["wave"].startswith(summary["scenario"])
                and r["mode"] == summary["mode"]
            ]
            assert len(group) == int(summary["attempts"])
            assert sum(not r["problems"] for r in group) == int(summary["requests"])
            close(sum(float(r["cpu_s"]) for r in group), summary["cpu_s"])
            intervals = {r["wave"] for r in group}
            assert len(intervals) == 3
            close(
                sum(
                    max(float(r["finish_s"]) for r in group if r["wave"] == w)
                    for w in intervals
                ),
                summary["elapsed_s"],
            )
            for r in group:
                if not r["problems"]:
                    assert r["test_event_sha256"] == reference[r["agent"], r["round"]]
        skipped = rows(root / "unchanged/skips.csv")
        assert len(skipped) == 9
        assert all(
            r["recognized_native_skip"] == r["unchanged_log"] == "True" for r in skipped
        )
        mixed = rows(root / "mixed/attempts.csv")
        assert sum(not r["problems"] for r in mixed) == 8
    print("Both sets of local, unchanged and mixed checks verified.")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable assertions by running Python without -O.")
    check_original()
    check_local(check_partial())
