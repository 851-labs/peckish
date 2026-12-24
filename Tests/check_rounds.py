#!/usr/bin/env python3
"""Recompute the published timing and coverage tables from the compact evidence."""

import argparse
import csv
import hashlib
import itertools
import json
import math
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from codevisor_changes import REVISION

if not __debug__:
    raise RuntimeError("Run the checks without -O.")


def read(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def median(rows, key):
    numbers = [float(r[key]) for r in rows if r[key]]
    return round(statistics.median(numbers), 3) if numbers else ""


def percent(x, y):
    if x == "" or y == "" or not y:
        return ""
    return round(100 * (1 - float(x) / float(y)), 2)


def number(rows, column):
    return round(sum(float(r[column]) for r in rows), 5)


def check(directory):
    attempts = read(directory / "attempts.csv")
    periods = read(directory / "periods.csv")
    meta = json.loads((directory / "settings.json").read_text())
    cases = {(r["round"], int(r["agent"])): r for r in read(directory / "inputs.csv")}
    assert len(cases) == 80 and len({r["source_sha256"] for r in cases.values()}) == 80
    assert len({r["test_sha256"] for r in cases.values()}) == 80
    plans = {
        int(r["agent"]): set(r["targets"].split("|"))
        for r in read(directory / "plans.csv")
    }
    assert len(plans) == 20 and sum(map(len, plans.values())) == 122
    coverage = {
        (r["mode"], r["round"], int(r["agent"])): r
        for r in read(directory / "coverage.csv")
    }
    assert len({info["settings"]["layout"] for info in meta.values()}) == 1
    assert (
        len(
            {
                info["settings"]["tool_sha256"]
                for name, info in meta.items()
                if name != "native"
            }
        )
        <= 1
    )
    groups = defaultdict(list)
    successful = {}
    for r in attempts:
        mode = r["mode"]
        phase = r["round"]
        i = int(r["agent"])
        key = (mode, phase, i)
        assert mode in meta and phase in meta[mode]["settings"]["rounds"]
        assert r["layout"] == meta[mode]["settings"]["layout"]
        width = int(meta[mode]["settings"]["wave_width"])
        assert int(r["window"]) == (i - 1) // width + 1
        assert 0 <= float(r["submit_s"]) <= float(r["start_s"])
        if r["layout"] != "stream" or phase == "a":
            assert float(r["submit_s"]) == 0
        assert all(
            cases[phase, i][f] == r[f]
            for f in ["source_sha256", "test_sha256", "module"]
        )
        assert abs(float(r["cpu_s"]) - float(r["user_s"]) - float(r["sys_s"])) < 0.001
        assert (
            abs(float(r["finish_s"]) - float(r["start_s"]) - float(r["elapsed_s"]))
            < 0.001
        )
        assert (
            abs(
                float(r["finish_s"])
                - float(r["submit_s"])
                - float(r["queue_and_run_s"])
            )
            < 0.001
        )
        assert float(r["elapsed_s"]) > 0
        if mode != "native":
            assert r["tool_sha256"] == meta[mode]["settings"]["tool_sha256"]
            assert r["state_key"]
        else:
            assert not r["tool_sha256"] and not r["state_key"]
        assert int(r["evictions"]) == len(
            [k for k in r["evicted_keys"].split("|") if k]
        )
        groups[key].append(r)
        if r["problems"]:
            assert int(r["status"]) != 0
            continue
        assert key not in successful and int(r["status"]) == 0
        successful[key] = r
        assert all(
            r[k] == "True"
            for k in [
                "exit_ok",
                "marker_ok",
                "style_ok",
                "coverage_ok",
                "time_ok",
                "native_build_ok",
                "network_ok",
            ]
        )
        assert r["network_hash"] == "a3e05aa4b32d4061"
        assert r["location"] == ("native" if mode == "native" else "shared")
        assert r["witness"] == cases[phase, i]["witness"]
        proof = coverage[key]
        assert (
            proof["event_sha256"] == r["test_event_sha256"]
            and proof["witness"] == r["witness"]
        )
        assert proof["selected_bundles"] == r["actual_bundles"]
        assert int(proof["passed"]) == int(r["passed"]) and int(
            proof["skipped"]
        ) == int(r["skipped"])
        assert int(r["tests"]) == int(proof["passed"]) + int(proof["skipped"])
        assert (
            int(r["bundles"])
            == len(set(r["actual_bundles"].split("|")))
            == int(proof["selected"])
        )
        if mode == "affected":
            assert set(r["actual_bundles"].split("|")) == plans[i]
        else:
            assert int(r["bundles"]) == 22 and int(proof["invocations"]) == 26
    assert set(coverage) == set(successful) == set(groups)
    invocations = defaultdict(dict)
    for event in read(directory / "invocations.csv"):
        k = event["mode"], event["round"], int(event["agent"])
        test = event["bundle"], event["anchor"]
        assert test not in invocations[k]
        invocations[k][test] = (
            int(event["passed"]),
            int(event["skipped"]),
            event["names_sha256"],
        )
    assert invocations.keys() == successful.keys()
    for k, values in invocations.items():
        mode, p, i = k
        assert sum(v[0] for v in values.values()) == int(coverage[k]["passed"])
        assert sum(v[1] for v in values.values()) == int(coverage[k]["skipped"])
        assert len(values) == int(coverage[k]["invocations"])
        assert {key[0] for key in values} == set(
            coverage[k]["selected_bundles"].split("|")
        )
        if "native" in meta:
            native = invocations["native", p, i]
            assert values == {
                t: f
                for t, f in native.items()
                if mode != "affected" or t[0] in plans[i]
            }
    findings = []
    for mode, record in meta.items():
        settings = record["settings"]
        assert (
            settings["source_manifest_sha256"]
            == hashlib.sha256((directory / "inputs.csv").read_bytes()).hexdigest()
        )
        assert settings["revision"] == REVISION
        phases = settings["rounds"]
        summary = record["summary"]
        all_rows = [r for r in attempts if r["mode"] == mode]
        spans = [r for r in periods if r["mode"] == mode]
        assert len(all_rows) == summary["attempts"]
        assert abs(number(all_rows, "cpu_s") - summary["cpu_s"]) < 0.001
        assert abs(number(spans, "elapsed_s") - summary["elapsed_s"]) < 0.001
        assert summary["successes"] == 20 * len(phases)
        if settings["layout"] == "stream":
            assert len(spans) == 1 and spans[0]["round"] == "all"
            for i in range(1, 21):
                for before, after in itertools.pairwise(phases):
                    assert float(successful[mode, before, i]["finish_s"]) <= float(
                        successful[mode, after, i]["submit_s"]
                    )
        else:
            width = settings["wave_width"]
            expected = [
                (n // width + 1, phase, min(width, 20 - n))
                for n in range(0, 20, width)
                for phase in phases
            ]
            assert [
                (int(s["window"]), s["round"], int(s["agents"])) for s in spans
            ] == expected
        for p in phases:
            for i in range(1, 21):
                k = (mode, p, i)
                r = successful[k]
                assert len({v["submit_s"] for v in groups[k]}) == 1
                assert int(r["attempt"]) == len(groups[k])
                assert sorted(int(t["attempt"]) for t in groups[k]) == list(
                    range(1, len(groups[k]) + 1)
                )
                if "native" in meta:
                    n = successful["native", p, i]
                    reference = (
                        "selected_control_sha256"
                        if mode == "affected"
                        else "test_event_sha256"
                    )
                    assert r["test_event_sha256"] == n[reference]
                    if mode == "full":
                        assert all(
                            r[x] == n[x]
                            for x in [
                                "passed",
                                "skipped",
                                "actual_bundles",
                                "summaries",
                            ]
                        )
        for span in spans:
            rows = [
                r
                for r in all_rows
                if r["window"] == span["window"]
                and span["round"] in ("all", r["round"])
            ]
            assert len(rows) == int(span["attempts"])
            assert len({r["agent"] for r in rows}) == int(span["agents"])
            assert abs(number(rows, "cpu_s") - float(span["cpu_s"])) < 0.001
            assert (
                abs(max(float(r["finish_s"]) for r in rows) - float(span["elapsed_s"]))
                < 0.001
            )
        assert number(spans, "attempts") == len(all_rows)
        scopes = {p: p for p in phases}
        if len(phases) > 1:
            scopes.update(warm=phases[1:], all=phases)
        for label, batch in scopes.items():
            rows = [r for r in all_rows if r["round"] in batch]
            wins = [r for r in rows if not r["problems"]]
            sections = [
                s
                for s in spans
                if s["round"] in batch or (s["round"] == "all" and label == "all")
            ]
            elapsed = number(sections, "elapsed_s") if sections else ""
            completions = sorted(float(r["queue_and_run_s"]) for r in wins)
            # Time from submission to the first command (native), or to
            # the first reserved execution graph (Peckish). That includes
            # Peckish's own planner, which can overlap other commands.
            admissions = sorted(
                float(r["start_s"])
                - float(r["submit_s"])
                + (float(r["admission_ms"]) / 1000 if mode != "native" else 0)
                for r in rows
                if r["attempt"] == "1"
            )
            assert len(admissions) == len(wins)
            assert min(admissions) >= -0.00002
            reasons = Counter(r["reason"] for r in wins)
            features = {
                "cold": sum(r["origin"] == "cold" for r in wins),
                "resumed": reasons["resumed worktree"],
                "forked": reasons["forked build"],
                "exact": reasons["exact snapshot"],
                "rolling": reasons["rolling state"],
                "recovered": reasons["recovered worktree"],
                "private_retry": reasons["private retry"],
            }
            findings.append(
                dict(
                    mode=mode,
                    phase=label,
                    requests=len(wins),
                    attempts=len(rows),
                    elapsed_s=elapsed,
                    wall_saved_pct="",
                    cpu_s=number(rows, "cpu_s"),
                    cpu_saved_pct="",
                    user_s=number(rows, "user_s"),
                    sys_s=number(rows, "sys_s"),
                    median_response_s=round(statistics.median(completions), 3),
                    p95_response_s=round(
                        completions[math.ceil(0.95 * len(completions)) - 1], 3
                    ),
                    median_pre_execution_s=round(statistics.median(admissions), 3),
                    p95_pre_execution_s=round(
                        admissions[math.ceil(0.95 * len(admissions)) - 1], 3
                    ),
                    median_build_s=median(wins, "swiftpm_build_s"),
                    median_plan_ms=median(wins, "plan_ms"),
                    median_setup_ms=median(wins, "setup_ms"),
                    median_style_overlap_ms=median(wins, "style_swift_overlap_ms"),
                    median_source_reads=median(wins, "reads"),
                    median_worker_reads=median(wins, "worker_reads"),
                    median_installs=median(wins, "files_installed"),
                    graph_hits=int(number(rows, "graph_hits")),
                    graph_evaluations=int(number(rows, "graph_evaluations")),
                    evictions=int(number(rows, "evictions")),
                    protected=int(number(rows, "protected")),
                    bundles=int(number(wins, "bundles")),
                    passed=int(number(wins, "passed")),
                    skipped=int(number(wins, "skipped")),
                    **features,
                )
            )
    if "native" in meta:
        reference = {r["phase"]: r for r in findings if r["mode"] == "native"}
        for row in findings:
            if row["mode"] != "native":
                base = reference[row["phase"]]
                row["wall_saved_pct"] = percent(row["elapsed_s"], base["elapsed_s"])
                row["cpu_saved_pct"] = percent(row["cpu_s"], base["cpu_s"])
    return findings


def run(directory, save=False):
    rows = check(directory)
    table = directory / "summary.csv"
    if save:
        with table.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    assert read(table) == [{k: str(v) for k, v in row.items()} for row in rows]
    for row in rows:
        print(
            *(
                row[k]
                for k in [
                    "mode",
                    "phase",
                    "requests",
                    "attempts",
                    "elapsed_s",
                    "wall_saved_pct",
                    "cpu_s",
                    "cpu_saved_pct",
                    "bundles",
                    "passed",
                ]
            )
        )
    print(
        "Verified input hashes, all attempts, coverage fingerprints, wall intervals, CPU and savings."
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument(
        "--save",
        action="store_true",
        help="Write the recomputed summary before checking it.",
    )
    args = p.parse_args()
    run(args.directory, args.save)
