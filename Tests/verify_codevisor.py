#!/usr/bin/env python3
"""Check the actual Swift Testing events in every native and optimized job on the pinned commit."""

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

if not __debug__:
    raise RuntimeError("Run the evidence check without -O.")

# Distinctive suite names at the pinned revision. Some bundles have a second
# Swift Testing invocation for the repository's main-serial-executor filter.
BUNDLES = {
    "CancelledWaitTests": "CodevisorTestSupportTests",
    "RFBWebSocketTransportTests": "ScreenSharingConnectionTests",
    "BenchIndexTests": "ScreenSharingBenchTests",
    "BenchSceneTimelineTests": "ScreenSharingBenchScenesTests",
    '"RGBA parsing and math"': "CodevisorThemingTests",
    '"JSONValue"': "ACPKitTests",
    '"ChatSession"': "CodevisorProtocolTests",
    "UnifiedDiffTests": "TranscriptKitTests",
    "StaticTextCacheTests": "StreamMarkdownTests",
    '"CodeHighlighter"': "CodeHighlighterTests",
    "PromptRequestTests": "CodevisorClientTests",
    "StillKeeperTests": "CodevisorBenchTests",
    "CloudMachineKeyLookupTests": "CodevisorCloudTests",
    "RFBOnceTests": "ScreenSharingTests",
    "ScreenSharingRaceTests": "ScreenSharingV2Tests",
    "ScreenSharingDeviceNameTests": "ScreenSharingPaneTests",
    "SharedNameTests": "CodevisorCoreTests",
    '"Autocomplete layout"': "AutocompleteTests",
    "SimulatorKeyboardTests": "SimulatorPaneTests",
    "ScreenSharingPreviewTests": "CodevisorCoreMacTests",
    '"Bot bubble row width"': "TranscriptSurfaceTests",
    "PageDeckTests": "CodevisorUITests",
    "VNCControlLeaseTests": "ScreenSharingTests",
    "NavigationRaceTests": "CodevisorCoreTests",
    "ControlLeaseTests": "CodevisorCoreMacTests",
    "CloudTunnelRaceTests": "CodevisorCloudTests",
}
ALL = set(BUNDLES.values())
assert len(ALL) == 22


def events(log, durations=None):
    # The parallel helper can interleave a parameter value containing a
    # newline with the next Swift Testing record. Start a new record at the
    # macOS start, success or skip glyph even mid-line. Keep every test name,
    # multiplicity and per-run total intact.
    log = re.sub(r"(?<=[^\n])(?=[\U001007c8\U0010105b\U0010065f] +(?:Test|Suite) )", "\n", log)
    entries = {}
    for chunk in re.split(r"^.\s+Test run started\.$", log, flags=re.M)[1:]:
        # SwiftPM may emit a '0 tests' summary for unmatched serial filters.
        summary = re.findall(r"Test run with (\d+) tests? (?:in \d+ suites? )?passed ", chunk)
        assert len(summary) == 1, ("incomplete Swift Testing run", chunk[-420:])
        n = int(summary[0])
        if n == 0:
            continue
        starts = set(re.findall(r"^.\s+Suite (.+?) started\.$", chunk, re.M))
        anchors = set(BUNDLES) & starts
        assert len(anchors) == 1, (anchors, sorted(starts)[:4])
        anchor = next(iter(anchors))
        key = (BUNDLES[anchor], anchor)
        assert key not in entries
        if durations is not None:
            times = re.findall(
                r"Test run with \d+ tests? (?:in \d+ suites? )?passed after ([0-9.]+) seconds?\.",
                chunk,
            )
            assert len(times) == 1, (key, "missing or duplicate invocation time")
            durations[key] = float(times[0])
        passed = Counter(
            re.findall(
                r"^.\s+Test (?!run with )(.+?) passed after [0-9.]+ seconds?\.$", chunk, re.M
            )
        )
        skipped = Counter(re.findall(r"^.\s+Test (.+?) skipped(?:\.(?: .*)?|:.*)$", chunk, re.M))
        assert sum(passed.values()) + sum(skipped.values()) == n, (
            key,
            n,
            passed.total(),
            skipped.total(),
        )
        entries[key] = (passed, skipped)
    return entries


def fingerprint(entries):
    data = [(key, [sorted(c.items()) for c in entries[key]]) for key in sorted(entries)]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def count(entries):
    return tuple(sum(sum(v[i].values()) for v in entries.values()) for i in (0, 1))


def read(lab, tag, index, mode):
    folder = lab / "batches" / tag
    path = folder / (f"{index:02}-swift.log" if mode == "native" else f"{index:02}.log")
    return events(path.read_text(errors="replace"))


def verify(lab, control, versions, save):
    with open(lab / "workload.csv") as f:
        workload = list(csv.DictReader(f))
    rows = []
    for item in workload:
        i = int(item["agent"])
        base = read(lab, control, i, "native")
        assert {k[0] for k in base} == ALL and len(base) == len(BUNDLES), (
            i,
            "incomplete baseline",
        )
        sel = set(json.loads((lab / "plans" / f"{i:02}.json").read_text())["tests"])
        for mode, tag in [("native", control), *versions]:
            expected = {k: v for k, v in base.items() if mode != "affected" or k[0] in sel}
            actual = base if mode == "native" else read(lab, tag, i, mode)
            assert expected.keys() == actual.keys(), (tag, i, expected.keys() ^ actual.keys())
            for key, values in expected.items():
                for a, b in zip(values, actual[key], strict=True):
                    assert a == b, (
                        tag,
                        i,
                        key,
                        "missing",
                        list((a - b).items())[:4],
                        "extra",
                        list((b - a).items())[:4],
                    )
            passed, skipped = count(actual)
            assert fingerprint(actual) == fingerprint(expected)
            rows.append(
                dict(
                    mode=mode,
                    agent=i,
                    module=item["module"],
                    bundles=len({k[0] for k in actual}),
                    invocations=len(actual),
                    passed=passed,
                    skipped=skipped,
                    matched_control=True,
                    test_event_digest=fingerprint(actual),
                    bundles_run=" | ".join(sorted({k[0] for k in actual})),
                )
            )
    if save:
        with save.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    for name in {r["mode"] for r in rows}:
        cases = [r for r in rows if r["mode"] == name]
        print(
            name,
            len(cases),
            {k: sum(r[k] for r in cases) for k in ["passed", "skipped", "bundles"]},
        )
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", type=Path)
    parser.add_argument("--native", default="native")
    parser.add_argument("--full", default="full")
    parser.add_argument("--affected", default="affected")
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    verify(args.lab, args.native, [("full", args.full), ("affected", args.affected)], args.save)
