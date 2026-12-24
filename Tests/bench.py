#!/usr/bin/env python3
"""Run real SwiftPM test builds in independent Git worktrees. macOS and the pinned Codevisor checkout are required."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import tempfile
import threading
import time
from diagnostic_bench import export
from smoke import git, TOOL

ROOT = Path("StreamMarkdown/Sources/StreamMarkdown")
MAIN = ROOT / "Views/StreamingWordSegmenter.swift"
TEST = Path("StreamMarkdown/Tests/StreamMarkdownTests/PeckishIsolationTests.swift")
FILTER = "StreamingWordSegmentationTests|StreamingSegmenterTests|PeckishIsolationTests"
TEMPLATE = r"""import Foundation
import Testing
@testable import StreamMarkdown

struct PeckishIsolationTests {
  @Test func worktreeMatchesExecutable() throws {
    let expected = try #require(ProcessInfo.processInfo.environment["PECKISH_EXPECTED"])
    print("WITNESS test started for \(expected)")
BODY
  }
}
"""


def prepare(base, count, mode):
    if mode == "spread":
        paths = [p.relative_to(base) for p in sorted((base / ROOT).rglob("*.swift"))[:count]]
        assert len(paths) == count
        for i, file in enumerate(paths):
            path = base / file
            path.write_text(
                path.read_text() + f'\nfunc peckishSample{i}() -> String {{ "seed" }}\n'
            )
        calls = ", ".join(f"peckishSample{i}()" for i in range(count))
        body = (
            "    let all = [" + calls + "]\n"
            "    let index = try #require(Int(expected.suffix(2)))\n"
            "    for i in all.indices {\n"
            '      #expect(all[i] == (i == index ? expected : "seed"))\n'
            "    }"
        )
    else:
        paths = [MAIN] * count
        old = "    text.utf8.allSatisfy { $0 <= 0x7f }"
        text = (base / MAIN).read_text()
        assert text.count(old) == 1
        (base / MAIN).write_text(
            text.replace(
                old,
                '    if text == "warm-seed" { return false }\n    return text.utf8.allSatisfy { $0 <= 0x7f }',
            )
        )
        token = '"warm-seed"' if mode == "identical" else "expected"
        body = (
            f"    #expect(!StreamingWordSegmenter.isASCII({token}))\n"
            '    #expect(StreamingWordSegmenter.isASCII(expected + "-unchanged"))'
        )
    (base / TEST).write_text(TEMPLATE.replace("BODY", body))
    git(base, "add", ".")
    git(base, "commit", "-qm", "Add behavior witness to reduced Codevisor target")
    return paths


def edit(w, base, path, i, tag, mode):
    old = (base / path).read_text()
    if mode == "spread":
        decl = f'func peckishSample{i}() -> String {{ "seed" }}'
        text = old.replace(decl, decl.replace('"seed"', f'"{tag}"'))
    elif mode == "identical":
        text = old
    else:
        text = old.replace('"warm-seed"', f'"{tag}"')
    assert text != old or mode == "identical"
    if (w / path).read_text() != text:
        (w / path).write_text(text)


def execute(w, cmd, env, log, token=None, expected=15):
    start = time.perf_counter()
    with log.open("wb") as out:
        p = subprocess.run(
            ["/usr/bin/time", "-lp", *cmd], cwd=w, env=env, stdout=out, stderr=out, timeout=1800
        )
    end = time.perf_counter()
    data = log.read_text(errors="replace")
    if p.returncode or (
        token
        and (
            f"WITNESS test started for {token}" not in data
            or not re.search(rf"Test run with {expected} tests (?:in \d+ suites )?passed", data)
        )
    ):
        raise RuntimeError(f"{w.name}, exit {p.returncode}\n" + data[-2400:])
    counters = dict(re.findall(r"^(user|sys) +([0-9.]+)$", data, re.M))
    files = re.findall(r"^Compile .+\.swift$", data, re.M)
    return dict(
        agent=w.name,
        seconds=round(end - start, 4),
        cpu=round(float(counters["user"]) + float(counters["sys"]), 3),
        swift_files=len(files),
        test_links=data.count("Link StreamMarkdownTests (arm64)"),
        modules=len(re.findall(r"^Emitting module for ", data, re.M)),
        ended=end,
    )


def benchmark(args, tmp):
    base = tmp / "reference"
    export(args.codevisor.resolve(), base)
    paths = prepare(base, args.count, args.case)
    agents = [tmp / f"agent{i:02d}" for i in range(args.count)]
    for w in agents:
        git(base, "worktree", "add", "-q", "--detach", str(w), "HEAD")
    env = dict(
        os.environ,
        PECKISH_WORKERS=str(args.workers),
        PECKISH_JOBS="4",
        PECKISH_KEEP="24",
        PECKISH_HOME=str(tmp / "cache"),
        LC_ALL="C",
    )
    phases = ["first", "edit", "rerun"][: args.phases]
    if args.converge:
        if args.case != "same-file":
            raise ValueError("Use --converge with --case same-file")
        phases.append("converge")
    test_count = 248 if args.suite == "all" else 15
    for kind in ["swift", "peckish"] if args.engine == "both" else [args.engine]:
        if args.prewarm and kind == "peckish":
            receipt = execute(base, [TOOL, "warm", "-v"], env, tmp / "warm.log")
            receipt.pop("ended")
            print(json.dumps(dict(phase="warm-up", **receipt)), flush=True)
        for step, stage in enumerate(phases):
            tokens = [f"wave{min(step, 1):02d}-job{i:02d}" for i in range(len(agents))]
            if stage == "converge":
                tokens = ["shared-revision"] * len(agents)
            for i, w in enumerate(agents):
                edit(w, base, paths[i], i, tokens[i], args.case)
            cmd = (
                ["/usr/bin/xcrun", "swift", "test", "-j", "4", "--disable-index-store"]
                if kind == "swift"
                else [TOOL, "test"]
            ) + ["-v"]
            if args.suite == "filtered":
                cmd += ["--filter", FILTER]
            # Submit all Peckish requests together. SwiftPM control uses the same
            # number of simultaneous active jobs; timed from batch submission.
            n = args.workers if kind == "swift" else len(agents)
            barrier = threading.Barrier(n) if kind != "swift" else None

            def job(i):
                if barrier:
                    barrier.wait(timeout=30)
                return execute(
                    agents[i],
                    cmd,
                    dict(env, PECKISH_EXPECTED=tokens[i]),
                    tmp / f"{kind}-{step}-{i}.log",
                    tokens[i],
                    test_count,
                )

            start = time.perf_counter()
            with ThreadPoolExecutor(n) as pool:
                rows = list(pool.map(job, range(len(agents))))
            elapsed = time.perf_counter() - start
            times = sorted(r["ended"] - start for r in rows)
            result = dict(
                engine=kind,
                case=args.case,
                phase=stage,
                requests=len(rows),
                tests=test_count * len(rows),
                seconds=round(elapsed, 3),
                median=round(statistics.median(times), 3),
                p95=round(times[math.ceil(0.95 * len(times)) - 1], 3),
                **{
                    k: round(sum(r[k] for r in rows), 3)
                    for k in ("cpu", "swift_files", "modules", "test_links")
                },
            )
            if args.details:
                for row in rows:
                    row["finished"] = round(row.pop("ended") - start, 4)
                result["jobs"] = rows
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "codevisor", type=Path, help="Local repository with the pinned public revision"
    )
    parser.add_argument("--engine", choices=["swift", "peckish", "both"], default="both")
    parser.add_argument("--case", choices=["same-file", "spread", "identical"], default="same-file")
    parser.add_argument("--count", type=int, choices=range(1, 26), default=20)
    parser.add_argument("--workers", type=int, choices=[1, 2, 3, 4], default=2)
    parser.add_argument("--phases", type=int, choices=[1, 2, 3], default=3)
    parser.add_argument("--suite", choices=["filtered", "all"], default="all")
    parser.add_argument(
        "--details",
        action="store_true",
        help="Include timings and compiler counts for each worktree",
    )
    parser.add_argument(
        "--converge",
        action="store_true",
        help="End with a new revision identical across all worktrees",
    )
    parser.add_argument("--prewarm", action="store_true")
    args = parser.parse_args()
    if not TOOL.exists():
        raise SystemExit("Run ./build.sh first.")
    with tempfile.TemporaryDirectory(prefix="peckish-build-") as tmp:
        benchmark(args, Path(tmp).resolve())
