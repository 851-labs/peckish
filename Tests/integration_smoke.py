#!/usr/bin/env python3
"""End-to-end tests of the SwiftPM target planner and machine scheduler on macOS."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from smoke import TOOL, git

PACKAGE = """// swift-tools-version: 6.2
import PackageDescription
let package = Package(
    name: "Tracker", platforms: [.macOS(.v15)],
    products: [.library(name: "Client", targets: ["Client"]),
               .library(name: "Independent", targets: ["Independent"])],
    targets: [
      .target(name: "Shared"),
      .target(name: "Client", dependencies: ["Shared"]),
      .target(name: "Independent"),
      .testTarget(name: "ClientTests", dependencies: ["Client"]),
      .testTarget(name: "SharedTests", dependencies: ["Shared"]),
      .testTarget(name: "OtherTests", dependencies: ["Independent"]),
    ])
"""
SOURCE = "Sources/Shared/Color.swift"
OTHER = "Sources/Independent/Label.swift"
CLIENT = "Sources/Client/Value.swift"
FILES = {
    ".gitignore": ".build/\n.swiftpm/\n",
    "Package.swift": PACKAGE,
    SOURCE: 'public let color = "red"\n',
    CLIENT: 'import Shared\npublic func display() -> String { color + "-A" }\n',
    OTHER: 'public let label = "name"\n',
    "Tests/ClientTests/Test.swift": """import Testing
import Foundation
import Client
@Test func render() throws {
    let env = ProcessInfo.processInfo.environment
    print("RAN-CLIENT " + display())
    if let barrier = env["PK_BARRIER"] {
        try Data("ready".utf8).write(to: URL(fileURLWithPath: barrier))
        let end = Date().addingTimeInterval(20)
        while !FileManager.default.fileExists(atPath: barrier + ".done") && Date() < end {
            Thread.sleep(forTimeInterval: 0.04)
        }
    }
    #expect(display() == env["PK_EXPECTED"])
}
""",
    "Tests/SharedTests/Test.swift": """import Testing
import Shared
@Test func verifyColor() { print("RAN-SHARED " + color); #expect(!color.isEmpty) }
""",
    "Tests/OtherTests/Test.swift": """import Testing
import Independent
@Test func verifyOther() { print("RAN-OTHER"); #expect(label == "name") }
""",
}


def fixture(at):
    at.mkdir(parents=True)
    for name, source in FILES.items():
        f = at / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(source)
    git(at, "init", "-q")
    git(at, "add", ".")
    git(at, "commit", "-qm", "Disposable graph fixture")
    return at


def invoke(root, env, *args, code=0):
    r = subprocess.run(
        [TOOL, *args], cwd=root, env=env, capture_output=True, text=True, timeout=180
    )
    assert r.returncode == code, (args, r.returncode, r.stdout[-600:], r.stderr[-900:])
    return r.stdout + r.stderr


def plan(root, env, *args):
    r = subprocess.run(
        [TOOL, "plan", "--json", *args],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def graph(work, env):
    a = fixture(work / "main package")
    b = work / "second checkout"
    git(a, "worktree", "add", "--detach", "-q", str(b), "HEAD")
    base = git(a, "rev-parse", "HEAD").strip()
    assert len(plan(a, env)["tests"]) == 3
    (a / CLIENT).write_text(FILES[CLIENT].replace("-A", "-B"))
    assert plan(a, env)["tests"] == ["ClientTests"]
    (a / SOURCE).write_text(FILES[SOURCE].replace("red", "blue"))
    git(a, "add", SOURCE)
    p = plan(a, env)
    assert p["tests"] == ["ClientTests", "SharedTests"]
    assert set(p["buildTargets"]) == {"Shared", "SharedTests", "Client", "ClientTests"}
    out = invoke(a, dict(env, PK_EXPECTED="blue-B"), "test", "--affected")
    assert "RAN-SHARED blue" in out and "RAN-CLIENT blue-B" in out and "RAN-OTHER" not in out
    assert (a / "Package.swift").read_text() == PACKAGE
    assert not (a / ".build").exists()
    (b / OTHER).write_text(FILES[OTHER].replace("name", "wrong"))
    assert plan(b, env)["tests"] == ["OtherTests"]
    out = invoke(b, env, "test", "--affected", code=1)
    assert "RAN-OTHER" in out and "RAN-CLIENT" not in out
    (b / OTHER).write_text(FILES[OTHER])
    out = invoke(b, env, "test")
    assert all(label in out for label in ["RAN-CLIENT red-A", "RAN-OTHER", "RAN-SHARED red"])
    assert (b / "Package.swift").read_text() == PACKAGE
    # Commit a bad independent module in the sandbox. Selecting ClientTests
    # must avoid compiling it. A full build must catch it.
    (a / OTHER).write_text("this_is_a_compile_error\n")
    git(a, "add", ".")
    git(a, "commit", "-qm", "Broken independent module to prove selection")
    (a / CLIENT).write_text(FILES[CLIENT].replace("-A", "-C"))
    assert plan(a, env)["tests"] == ["ClientTests"]
    out = invoke(a, dict(env, PK_EXPECTED="blue-C"), "test", "--affected")
    assert "RAN-CLIENT blue-C" in out and "RAN-OTHER" not in out
    assert "this_is_a_compile_error" in invoke(a, env, "test", code=1)
    assert len(plan(a, env, "--base", base)["tests"]) == 3
    # Additional unowned files and manifest changes force the complete suite.
    (a / "other-input").write_text("config\n")
    assert len(plan(a, env)["tests"]) == 3
    (a / "other-input").unlink()
    (a / "Package.swift").write_text(PACKAGE + "\n")
    assert len(plan(a, env)["tests"]) == 3
    (a / "Package.swift").write_text(PACKAGE)
    (a / SOURCE).unlink()
    assert plan(a, env)["tests"] == ["ClientTests", "SharedTests"]
    assert "Choose" in invoke(a, env, "test", "--affected", "--filter", "foo", code=2)
    assert "Git revision" in invoke(a, env, "plan", "--base", "--bad", code=2)
    print(
        "✓ Changed, staged, committed, untracked and deleted inputs. Selective builds, dependency closure, full fallback and independent failures."
    )


def wait_for(test, seconds=120):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if test():
            return
        time.sleep(0.06)
    raise AssertionError("Timed out waiting for the expected state.")


def scheduler(work, env):
    left = fixture(work / "repo A")
    right = fixture(work / "repo B")
    cfg = dict(env, PECKISH_JOBS="2", PECKISH_BUDGET="2")
    a = dict(cfg, PECKISH_HOME=str(work / "first cache"))
    b = dict(cfg, PECKISH_HOME=str(work / "second cache"))
    for repo, e in [(left, a), (right, b)]:
        invoke(repo, e, "test")
    marker = work / "barrier"

    def launch(repo, e, barrier=None):
        e = dict(e)
        if barrier is not None:
            e["PK_BARRIER"] = str(barrier)
        return subprocess.Popen(
            [TOOL, "test"],
            cwd=repo,
            env=e,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def machine():
        return invoke(work, cfg, "machine")

    first = launch(left, a, marker)
    try:
        wait_for(marker.exists)
        assert "2/2 reserved" in machine()
        other = launch(right, b)
        try:
            wait_for(lambda: "1 waiting" in machine(), seconds=12)
            assert other.poll() is None
            other.terminate()
            out, err = other.communicate(timeout=10)
            assert other.returncode != 0 and "RAN-CLIENT" not in out, (out, err)
            wait_for(lambda: "0 waiting" in machine())
        finally:
            if other.poll() is None:
                other.kill()
                other.wait()
        second = launch(right, b)
        try:
            wait_for(lambda: "1 waiting" in machine(), seconds=12)
            Path(str(marker) + ".done").touch()
            pair = [p.communicate(timeout=120) for p in (first, second)]
            assert first.returncode == second.returncode == 0, pair
            assert all("RAN-CLIENT" in v[0] for v in pair)
            assert "Waiting for shared machine capacity" in pair[1][1]
        finally:
            if second.poll() is None:
                second.kill()
                second.wait()
    finally:
        Path(str(marker) + ".done").touch()
        if first.poll() is None:
            first.wait(timeout=50)
    # A stale ticket left by a dead owner is reclaimable even if malformed.
    stale = Path(cfg["PECKISH_SCHEDULER_DIR"]) / "live-stale"
    stale.write_text("stale")
    assert "0/2 reserved" in machine() and not stale.exists()
    x, y = work / "x", work / "y"
    clients = [
        launch(left, dict(a, PECKISH_JOBS="1"), x),
        launch(right, dict(b, PECKISH_JOBS="1"), y),
    ]
    try:
        wait_for(lambda: x.exists() and y.exists())
        assert "2 active" in machine()
    finally:
        for path in (x, y):
            Path(str(path) + ".done").touch()
        for client in clients:
            result = client.communicate(timeout=120)
            assert client.returncode == 0, result
    assert "0/2 reserved" in machine()
    assert "PECKISH_BUDGET" in invoke(work, dict(cfg, PECKISH_BUDGET="0"), "machine", code=2)
    print(
        "✓ Machine reservations across unrelated repositories and cache roots. Cancellation, stale-ticket recovery and simultaneous half-budget jobs."
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="peckish-integration-") as name:
        root = Path(name).resolve()
        env = dict(
            os.environ,
            PECKISH_HOME=str(root / "builds"),
            PECKISH_SCHEDULER_DIR=str(root / "schedule"),
            PECKISH_JOBS="3",
            PECKISH_WORKERS="1",
            PECKISH_BUDGET="4",
            PK_EXPECTED="red-A",
        )
        graph(root, env)
        scheduler(root, env)
