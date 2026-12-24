#!/usr/bin/env python3
"""Reparse original Swift Testing streams, check matched inputs, and export evidence."""

import argparse
import csv
import json
import re
import shutil
import statistics
from pathlib import Path

from codevisor_bench import digest, write_csv
from codevisor_changes import REVISION
from round_workload import AGENTS, get
from verify_codevisor import ALL, BUNDLES, count, events, fingerprint

if not __debug__:
    raise RuntimeError("Run all evidence checks without -O.")


def read_csv(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def read_json(file):
    return json.loads(file.read_text())


def failed_attempts(path, rows):
    records = []
    for row in rows:
        if not row["problems"]:
            continue
        label = row["label"]
        log = path / (label + ".swift.log")
        if not log.exists():
            log = path / (label + ".log")
        assert digest(log) == row["test_log_sha256"]
        raw = log.read_text(errors="replace")
        locations = set(
            re.findall(r"recorded an issue at (?:.*?/)?([\w+.-]+\.swift:\d+:\d+)", raw)
        )
        bundles = set(re.findall(r"([A-Za-z0-9_]+Tests) failed or did not run", raw))
        records.append(
            {
                "label": label,
                "mode": row["mode"],
                "agent": row["agent"],
                "round": row["round"],
                "exit_code": row["status"],
                "cpu_s": row["cpu_s"],
                "command_s": row["wall_s"],
                "failed_bundles": "|".join(sorted(bundles)),
                "reported_issues": "|".join(sorted(locations)),
                "bundle_timeout": "ran past 10 min" in raw,
                "log_sha256": row["test_log_sha256"],
            }
        )
    return records


def validate_raw(path, item, row, plan, durations=None):
    label = row["label"]
    caller = path / (label + ".log")
    native_log = row["mode"] == "native" or row["reason"] == "native full check"
    stream = path / (label + ".swift.log") if native_log else caller
    assert digest(caller) == row["log_sha256"]
    assert digest(stream) == row["test_log_sha256"]
    report = caller.read_text(errors="replace")
    if durations is not None:
        row["protected"] = report.count(
            "[peckish] Kept recently used or requested Swift state"
        )
        evicted = re.findall(
            r"\[peckish\] Evicted Swift state · ([a-f0-9]{12})", report
        )
        row["evictions"] = len(evicted)
        row["evicted_keys"] = "|".join(evicted)
        action = re.search(
            r"\[peckish\] Location · shared · [^\n]+ · ([a-f0-9]{12})", report
        )
        row["state_key"] = action[1] if action else ""
    raw = stream.read_text(errors="replace")
    for unit in ("user", "sys", "real"):
        m = re.search("^" + unit + r"\s+(\d+(?:\.\d+)?)\s*$", report, re.MULTILINE)
        assert m and float(m[1]) == float(
            row["wall_s" if unit == "real" else unit + "_s"]
        )
    assert abs(float(row["cpu_s"]) - float(row["user_s"]) - float(row["sys_s"])) < 0.001
    for key in ["source_sha256", "test_sha256"]:
        assert row[key] == item[key]
    if row["problems"]:
        assert int(row["status"]) != 0, (label, row["problems"])
        return None
    assert int(row["status"]) == 0
    assert "✓ swift:format:check" in report and "✓ swift:lint" in report
    assert "Build complete!" in raw
    assert "codevisor-net build:swift a3e05aa4b32d4061: reusing the shared build" in raw
    assert re.findall(r"^PECKISH-WITNESS-.*$", raw, re.MULTILINE) == [item["witness"]]
    ran = events(raw, durations)
    subset = set(plan["tests"]) if row["mode"] == "affected" else ALL
    assert set(ran) == {(b, a) for a, b in BUNDLES.items() if b in subset}
    assert count(ran) == (int(row["passed"]), int(row["skipped"]))
    assert fingerprint(ran) == row["test_event_sha256"]
    return ran


def save_test_times(scratch, rows, out):
    table = []
    for r in rows:
        if r["problems"]:
            continue
        log = scratch / (r["label"] + ".swift.log")
        if not log.exists():
            log = scratch / (r["label"] + ".log")
        assert digest(log) == r["test_log_sha256"]
        durations = {}
        ran = events(log.read_text(errors="replace"), durations)
        assert fingerprint(ran) == r["test_event_sha256"]
        longest = max(durations, key=durations.get)
        table.append(
            {
                "label": r["label"],
                "mode": r["mode"],
                "agent": r["agent"],
                "round": r["round"],
                "command_s": r["wall_s"],
                "swiftpm_build_s": r["swiftpm_build_s"],
                "serial_core_mac_s": durations.get(
                    ("CodevisorCoreMacTests", "ControlLeaseTests"), ""
                ),
                "longest_bundle": longest[0],
                "longest_invocation_anchor": longest[1],
                "longest_invocation_s": durations[longest],
                "test_log_sha256": r["test_log_sha256"],
            }
        )
    write_csv(out / "test-durations.csv", table)


def summarize_raw(lab, tags, out):
    items = get(lab)
    out.mkdir(parents=True, exist_ok=True)
    paths = [lab / "round-runs" / tag for tag in tags]
    metadata = {}
    observations = []
    invocations = []
    periods = []
    resources = []
    attempts = {}
    failures = []
    for path in paths:
        info = read_json(path / "settings.json")
        mode = info["mode"]
        assert info["revision"] == REVISION and mode not in attempts
        assert info["source_manifest_sha256"] == digest(lab / "rounds.csv")
        rows = read_csv(path / "attempts.csv")
        completion = read_json(path / "complete.json")
        assert len(rows) == completion["attempts"]
        assert len([r for r in rows if not r["problems"]]) == completion["successes"]
        assert abs(sum(float(r["cpu_s"]) for r in rows) - completion["cpu_s"]) < 0.001
        assert {r["mode"] for r in rows} == {mode}
        period = read_csv(path / "periods.csv")
        assert (
            abs(sum(float(r["elapsed_s"]) for r in period) - completion["elapsed_s"])
            < 0.001
        )
        attempts[mode] = rows
        failures.extend(failed_attempts(path, rows))
        periods.extend(period)
        metadata[mode] = {"settings": info, "summary": completion}
        for sample_file in sorted(path.glob("resources*.csv")):
            samples = read_csv(sample_file)
            if samples:
                resources.append(
                    {
                        "mode": mode,
                        "file": sample_file.name,
                        "samples": len(samples),
                        "peak_frontends": max(
                            int(s["swift_frontends"]) for s in samples
                        ),
                        "peak_helpers": max(int(s["test_helpers"]) for s in samples),
                        "median_outside_cores_est": statistics.median(
                            float(s["outside_cores_est"]) for s in samples
                        ),
                        "samples_other_compilers": sum(
                            int(s["other_compilers"]) > 0 for s in samples
                        ),
                        "minimum_free_gib": min(
                            float(s["free_disk_gib"]) for s in samples
                        ),
                    }
                )
    assert len({record["settings"]["layout"] for record in metadata.values()}) == 1
    assert len({record["settings"]["wave_width"] for record in metadata.values()}) == 1
    assert len({record["settings"]["rounds"] for record in metadata.values()}) == 1
    assert (
        len(
            {
                record["settings"]["tool_sha256"]
                for name, record in metadata.items()
                if name != "native"
            }
        )
        <= 1
    )
    assert (
        len(
            {
                json.dumps(record["settings"]["versions"], sort_keys=True)
                for record in metadata.values()
            }
        )
        == 1
    )
    phases = metadata[next(iter(attempts))]["settings"]["rounds"]
    keylist = [(s, i) for s in phases for i in AGENTS]
    plans = {i: read_json(lab / "plans" / f"{i:02}.json") for i in AGENTS}
    expected = []
    for i in AGENTS:
        expected.append(
            {
                "agent": i,
                "targets": "|".join(plans[i]["tests"]),
                "paths": "|".join(plans[i]["files"]),
                "dependencies": "|".join(plans[i]["buildTargets"]),
            }
        )
    locations = {
        record["settings"]["mode"]: lab / "round-runs" / record["settings"]["tag"]
        for record in metadata.values()
    }
    by_case = {m: {} for m in attempts}
    for mode, rows in attempts.items():
        for r in rows:
            key = (r["round"], int(r["agent"]))
            by_case[mode].setdefault(key, []).append(r)
        assert set(by_case[mode]) == set(keylist), mode
    for phase, i in keylist:
        key = (phase, i)
        item = items[key]
        native = None
        for mode in sorted(attempts, key=lambda m: m != "native"):
            runs = sorted(by_case[mode][key], key=lambda r: int(r["attempt"]))
            assert [int(r["attempt"]) for r in runs] == list(range(1, len(runs) + 1))
            assert sum(not r["problems"] for r in runs) == 1
            for r in runs:
                try:
                    durations = {}
                    ran = validate_raw(locations[mode], item, r, plans[i], durations)
                except Exception as problem:
                    raise ValueError((mode, r["label"], str(problem))) from problem
            assert ran
            if mode == "native":
                native = ran
            if native:
                reference = {
                    k: v
                    for k, v in native.items()
                    if mode != "affected" or k[0] in plans[i]["tests"]
                }
                # Separate counters of passes and skips, keyed by bundle and
                # native runner invocation. Keep repeated test names intact.
                assert ran == reference, (mode, key)
            n_pass, n_skip = count(ran)
            for (bundle, anchor), result in sorted(ran.items()):
                invocations.append(
                    {
                        "mode": mode,
                        "round": phase,
                        "agent": i,
                        "bundle": bundle,
                        "anchor": anchor,
                        "runner_duration_s": durations[bundle, anchor],
                        "passed": sum(result[0].values()),
                        "skipped": sum(result[1].values()),
                        "names_sha256": fingerprint({(bundle, anchor): result}),
                    }
                )
            observations.append(
                {
                    "mode": mode,
                    "round": phase,
                    "agent": i,
                    "module": item["module"],
                    "selected": len({k[0] for k in ran}),
                    "invocations": len(ran),
                    "passed": n_pass,
                    "skipped": n_skip,
                    "witness": item["witness"],
                    "event_sha256": fingerprint(ran),
                    "matches_native": "yes"
                    if native
                    else "no native reference in this set",
                    "selected_bundles": "|".join(sorted({k[0] for k in ran})),
                }
            )
    write_csv(out / "attempts.csv", [r for rows in attempts.values() for r in rows])
    if failures:
        write_csv(out / "failures.csv", failures)
    write_csv(out / "periods.csv", periods)
    write_csv(out / "coverage.csv", observations)
    write_csv(out / "invocations.csv", invocations)
    write_csv(out / "plans.csv", expected)
    if resources:
        write_csv(out / "resources.csv", resources)
    shutil.copy2(lab / "rounds.csv", out / "inputs.csv")
    (out / "settings.json").write_text(json.dumps(metadata, indent=2) + "\n")
    print(
        "Replayed",
        sum(len(rows) for rows in attempts.values()),
        "logs, checked",
        len(observations),
        "successful requests.",
    )


def local(lab, tag, out):
    path = lab / "round-runs" / tag
    rows = read_csv(path / "attempts.csv")
    items = get(lab)
    groups = {}
    for row in rows:
        i = int(row["agent"])
        item = items[row["round"], i]
        plan = read_json(lab / "plans" / f"{i:02}.json")
        result = validate_raw(path, item, row, plan)
        if row["wave"] == "prime" or not result:
            continue
        key = (row["wave"][:-1], i, row["round"])
        assert row["mode"] not in groups.setdefault(key, {})
        groups[key][row["mode"]] = result
    assert len(groups) == 9
    assert all(v["native"] == v["local"] for v in groups.values())
    out.mkdir(parents=True, exist_ok=True)
    write_csv(out / "attempts.csv", rows)
    save_test_times(path, rows, out)
    if failures := failed_attempts(path, rows):
        write_csv(out / "failures.csv", failures)
    for file in ["settings.json", "complete.json"]:
        shutil.copy2(path / file, out / file)
    summary = []
    direct = []
    for r in rows:
        if (
            not r["wave"].startswith("solo")
            or r["problems"]
            or (r["mode"] != "native" and r["reason"] != "native full check")
        ):
            continue
        text = (path / (r["label"] + ".log")).read_text(errors="replace")
        m = re.search(r"^Total\s+([0-9.]+)s\s*$", text, re.MULTILINE)
        if m:
            direct.append(
                {
                    "label": r["label"],
                    "mode": r["mode"],
                    "round": r["round"],
                    "wall_s": r["wall_s"],
                    "codevisor_total_s": m[1],
                    "outside_reported_total_s": round(
                        float(r["wall_s"]) - float(m[1]), 2
                    ),
                    "log_sha256": r["log_sha256"],
                }
            )
    if len(direct) == 6:
        write_csv(out / "dispatch.csv", direct)
    for name in ["solo", "pair"]:
        for mode in ["native", "local"]:
            group = [
                r for r in rows if r["wave"].startswith(name) and r["mode"] == mode
            ]
            waves = sorted({r["wave"] for r in group})
            times = [
                max(float(r["finish_s"]) for r in group if r["wave"] == w)
                for w in waves
            ]
            wins = [r for r in group if not r["problems"]]
            assert len(times) == 3 and len(wins) == (3 if name == "solo" else 6)
            summary.append(
                {
                    "scenario": name,
                    "mode": mode,
                    "attempts": len(group),
                    "requests": len(wins),
                    "cpu_s": round(sum(float(r["cpu_s"]) for r in group), 2),
                    "elapsed_s": round(sum(times), 3),
                    "median_makespan_s": round(statistics.median(times), 3),
                    "median_build_s": statistics.median(
                        float(r["swiftpm_build_s"]) for r in wins
                    ),
                    "matched_runs": len(wins),
                    "passed": sum(int(r["passed"]) for r in wins),
                    "skipped": sum(int(r["skipped"]) for r in wins),
                }
            )
    write_csv(out / "summary.csv", summary)
    for row in summary:
        print(row)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("tags", nargs="+")
    parser.add_argument("--local", action="store_true")
    a = parser.parse_args()
    if a.local:
        local(a.lab.resolve(), a.tags[0], a.destination)
    else:
        summarize_raw(a.lab.resolve(), a.tags, a.destination)
