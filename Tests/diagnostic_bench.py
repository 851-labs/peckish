#!/usr/bin/env python3
"""Replay the two-file workload with a local checkout of the public Codevisor source."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile
from threading import Barrier
import time

from smoke import TOOL, expect, git

SHA = "aa674c0c1901a8006066dfe9f4a6510a1f476507"
TARGET = "StreamMarkdown"
BUILD = ["xcrun", "swift", "build", "-j", "4", "--target", TARGET]
# A small, independent manifest for the target and its immediate support code.
MANIFEST = """// swift-tools-version: 6.2
import PackageDescription
let flags: [SwiftSetting] = [.swiftLanguageMode(.v6), .treatAllWarnings(as: .error)]
let package = Package(
  name: "CodevisorKit", defaultLocalization: "en", platforms: [.macOS("26.0"), .iOS("26.0")],
  products: [.library(name: "StreamMarkdown", targets: ["StreamMarkdown"])],
  targets: [
    .target(name: "CodevisorTestSupport", path: "TestSupport", swiftSettings: flags),
    .target(name: "CMD4C", path: "StreamMarkdown/Vendor/CMD4C", publicHeadersPath: "include",
            cSettings: [.treatAllWarnings(as: .error)]),
    .target(name: "MarkdownCore", dependencies: ["CMD4C"], path: "MarkdownCore/Sources/MarkdownCore", swiftSettings: flags),
    .target(name: "DefaultBrowser", path: "DefaultBrowser/Sources/DefaultBrowser", swiftSettings: flags),
    .target(name: "StreamMarkdown", dependencies: ["MarkdownCore", "DefaultBrowser"],
            path: "StreamMarkdown/Sources/StreamMarkdown", swiftSettings: flags),
    .testTarget(name: "StreamMarkdownTests", dependencies: ["CodevisorTestSupport", "StreamMarkdown"],
                path: "StreamMarkdown/Tests/StreamMarkdownTests", swiftSettings: flags)
  ])
"""
VIEWS = Path("StreamMarkdown/Sources/StreamMarkdown/Views")
FILES = [VIEWS / "StreamingWordSegmenter.swift", VIEWS / "StreamingTextAnimationVisibility.swift"]


def export(cv, base):
    base.mkdir()
    inputs = [
        "packages/swift/" + s
        for s in ("DefaultBrowser", "MarkdownCore", "TestSupport", "StreamMarkdown")
    ]
    if git(cv, "rev-parse", "--verify", SHA + "^{commit}").strip() != SHA:
        raise SystemExit("The pinned revision is missing.")
    # Read only the selected paths from a fixed public revision.
    data = subprocess.check_output(["git", "archive", "--format=tar", SHA, "--", *inputs], cwd=cv)
    subprocess.run(
        ["/usr/bin/tar", "-xf", "-", "--strip-components", "2"], input=data, cwd=base, check=True
    )
    (base / "Package.swift").write_text(MANIFEST)
    (base / ".gitignore").write_text(".build/\n.swiftpm/\n")
    git(base, "init", "-q")
    git(base, "add", ".")
    git(base, "commit", "-qm", "benchmark")
    assert len(list((base / "StreamMarkdown/Sources/StreamMarkdown").rglob("*.swift"))) == 117


def build(where):
    r = subprocess.run(
        BUILD, cwd=where, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300
    )
    if r.returncode:
        raise RuntimeError(r.stdout[-1400:])


def edit(base, i, trial):
    path = FILES[i % 2]
    text = (base / path).read_text()
    n = 1 + i + 23 * trial
    if i % 2:
        changed = text.replace("generation &+= 1", f"generation &+= {n + 2}")
    else:
        changed = text.replace(
            "text.utf8.allSatisfy { $0 <= 0x7f }", f"text.utf8.allSatisfy {{ $0 <= {126 - n} }}"
        )
    assert changed != text
    return path, changed


def burst(kind, base, workers, trial):
    n = len(workers)
    barrier = Barrier(n)
    is_check = kind == "diagnostics"
    snapshots = [edit(base, i, trial) for i in range(20)]
    if is_check:
        for agent, (path, text) in zip(workers, snapshots):
            (agent / path).write_text(text)
    else:
        for worker in workers:
            for p in FILES:
                if (worker / p).read_bytes() != (base / p).read_bytes():
                    shutil.copyfile(base / p, worker / p)
        with ThreadPoolExecutor(n) as pool:
            list(pool.map(build, workers))

    def one(worker):
        barrier.wait(timeout=20)
        done = []
        for i in range(worker, 20, n):
            if is_check:
                expect(workers[worker], "no_issues_in_scope", 0)
            else:
                # The even number of slots keeps one source path warm per slot.
                path, text = snapshots[i]
                (workers[worker] / path).write_text(text)
                build(workers[worker])
            done.append(time.monotonic() - start)
        return done

    start = time.monotonic()
    with ThreadPoolExecutor(n) as pool:
        replies = sorted(t for r in pool.map(one, range(n)) for t in r)
    print(
        json.dumps(
            dict(
                stage=kind,
                trial=trial + 1,
                workers=n,
                replies=len(replies),
                median_s=round(statistics.median(replies), 3),
                p95_s=round(replies[18], 3),
                wall_s=round(time.monotonic() - start, 3),
            )
        ),
        flush=True,
    )


def main(args, tmp):
    base = tmp / "reference"
    export(args.codevisor.resolve(), base)
    agents = [tmp / f"a{i:02}" for i in range(20)]
    slots = [tmp / f"slot{i}" for i in range(args.slots)]
    for w in agents + slots:
        git(base, "worktree", "add", "-q", "--detach", str(w), "HEAD")
    log = tmp / "server.log"
    with log.open("wb") as f:
        server = subprocess.Popen([TOOL, "serve", "--target", TARGET], cwd=base, stdout=f, stderr=f)
    try:
        deadline = time.monotonic() + 300
        while "Peckish ready" not in log.read_text():
            if server.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(log.read_text()[-1500:])
            time.sleep(0.1)
        for i in [0, 1]:
            path, text = edit(base, i, 4)
            (agents[i] / path).write_text(text)
            expect(agents[i], "no_issues_in_scope", 0)
        for trial in range(args.trials):
            if trial % 2:
                burst("diagnostics", base, agents, trial)
            burst("incremental", base, slots, trial)
            if trial % 2 == 0:
                burst("diagnostics", base, agents, trial)
        expect(base, "stopped", 0, "stop")
        assert server.wait(timeout=15) == 0
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "codevisor", type=Path, help="Local Git checkout containing the pinned Codevisor revision"
    )
    parser.add_argument("--slots", choices=[2, 4], type=int, default=2)
    parser.add_argument("--trials", choices=[1, 2, 3], type=int, default=1)
    args = parser.parse_args()
    if not TOOL.exists():
        raise SystemExit("Run ./build.sh first.")
    with tempfile.TemporaryDirectory(prefix="peckish-bench-") as td:
        main(args, Path(td).resolve())
