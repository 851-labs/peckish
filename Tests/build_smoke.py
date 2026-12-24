#!/usr/bin/env python3
"""Real SwiftPM executable, test, failure and stale-input checks. Uses disposable files."""

import concurrent.futures
from pathlib import Path
import os
import subprocess
import tempfile
import time
from smoke import TOOL, git

MANIFEST = """// swift-tools-version: 6.2
import PackageDescription
let package = Package(
    name: "Roster", platforms: [.macOS(.v15)],
    products: [.executable(name: "print-agent", targets: ["Show"])],
    targets: [
      .target(name: "Core"),
      .executableTarget(name: "Show", dependencies: ["Core"]),
      .testTarget(name: "CoreTests", dependencies: ["Core"]),
    ])
"""
SOURCE = Path("Sources/Core/Identity.swift")
BODY = 'public func identity() -> String { "worker-one" }\n'
TEST = r"""import Foundation
import Testing
import Core

@Test func testIdentity() throws {
    let env = ProcessInfo.processInfo.environment
    let expected = try #require(env["PECKISH_EXPECTED"])
    print("EXECUTED " + identity())
    if let path = env["PECKISH_TEST_MARK"] {
        try Data("started".utf8).write(to: URL(fileURLWithPath: path))
        Thread.sleep(forTimeInterval: 0.75)
    }
    #expect(expected == identity())
}
"""


def run(where, *args, expected="worker-one", code=0, **extra):
    p = subprocess.run(
        [TOOL, *args],
        cwd=where,
        env=dict(
            os.environ, PECKISH_WORKERS="1", PECKISH_JOBS="3", PECKISH_EXPECTED=expected, **extra
        ),
        text=True,
        capture_output=True,
        errors="replace",
        timeout=180,
    )
    if p.returncode != code:
        raise AssertionError((args, p.returncode, code, (p.stdout + p.stderr)[-1800:]))
    return p.stdout + p.stderr


def test(tmp):
    folder = "Local Package"
    ref = tmp / "main" / folder
    a, b, c = [tmp / n / folder for n in ["worktree A", "worktree B", "worktree C"]]
    for file, data in [
        ("Package.swift", MANIFEST),
        (SOURCE, BODY),
        ("Sources/Show/main.swift", 'import Core\nprint("id=" + identity())\n'),
        ("Tests/CoreTests/Identity.swift", TEST),
        (".gitignore", ".build/\n.swiftpm/\n"),
    ]:
        path = ref / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    git(ref.parent, "init", "-q")
    git(ref.parent, "add", ".")
    git(ref.parent, "commit", "-qm", "Test")
    for w in (a, b, c):
        git(ref.parent, "worktree", "add", "-q", "--detach", str(w.parent), "HEAD")
    (b / SOURCE).write_text(BODY.replace("worker-one", "worker-two"))
    git(b, "add", str(SOURCE))
    run(ref, "warm")
    assert "saved" in run(ref, "pool")
    # One prebuilt checkout, two independent revisions and repeated test invocations.
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        f1 = pool.submit(run, a, "test", "--filter", "testIdentity", "-v")
        f2 = pool.submit(run, b, "test", "--filter", "testIdentity", "-v", expected="worker-two")
        left, right = f1.result(), f2.result()
    assert "EXECUTED worker-one" in left and "EXECUTED worker-two" in right
    assert "clone-identical" in left and "Compile Identity.swift" not in left
    assert "Compile Identity.swift" in right
    rerun = run(a, "test", "--filter", "testIdentity", "-v")
    assert "EXECUTED worker-one" in rerun and "Compile Identity.swift" not in rerun
    print(
        "✓ Real Swift tests ran independently. An unchanged test rerun needed no source compilation."
    )
    for w in [a, b]:
        run(w, "build", "--product", "print-agent")

    def product(w):
        return Path(run(w, "products").strip()) / "print-agent"

    def execute(w):
        return subprocess.check_output([product(w)], text=True).strip()

    assert product(a) != product(b)
    assert execute(a) == "id=worker-one" and execute(b) == "id=worker-two"
    # A change of API breaks an unchanged executable source. A stale product must not be published.
    (a / SOURCE).write_text("public func identity() -> Int { 42 }\n")
    assert "error:" in run(a, "build", "--product", "print-agent", code=1)
    assert execute(a) == "id=worker-one"
    (a / SOURCE).write_text(BODY.replace("worker-one", "worker-new"))
    run(a, "build", "--product", "print-agent")
    assert execute(a) == "id=worker-new" and execute(b) == "id=worker-two"
    print(
        "✓ Both executables survived worker reuse. Swift caught an API break and a fixed build replaced only its own output."
    )
    failed = run(b, "test", "--filter", "testIdentity", expected="incorrect", code=1)
    assert "EXECUTED worker-two" in failed
    assert "EXECUTED worker-two" in run(
        b, "test", "--filter", "testIdentity", expected="worker-two"
    )
    assert "No matching" in run(b, "test", "--filter", "nonexistentXXX", code=4)
    assert "Unsupported" in run(b, "test", "--skip-build", code=2)
    print(
        "✓ An actual failed assertion and an empty filter returned nonzero. Cached test results were never substituted."
    )
    # Untracked source creation and deletion must both be reflected in SwiftPM.
    extra = c / "Sources/Core/Another.swift"
    extra.write_text('func another() -> String { "untracked" }\n')
    (c / SOURCE).write_text("public func identity() -> String { another() }\n")
    assert "EXECUTED untracked" in run(c, "test", expected="untracked")
    extra.unlink()
    assert "error:" in run(c, "build", code=1)
    (c / SOURCE).write_text(BODY)
    print("✓ New untracked Swift inputs and subsequent deletions reached the compiler.")
    # Change source after the test starts, before it completes.
    marker = tmp / "started"
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        future = pool.submit(run, c, "test", PECKISH_TEST_MARK=str(marker), code=3)
        end = time.monotonic() + 90
        while not marker.exists() and not future.done() and time.monotonic() < end:
            time.sleep(0.02)
        if not marker.exists():
            raise AssertionError(future.result())
        (c / SOURCE).write_text(BODY.replace("worker-one", "worker-later"))
        assert "discarded" in future.result()
    assert "EXECUTED worker-later" in run(c, "test", expected="worker-later")
    assert not any((w / ".build").exists() for w in (a, b, c, ref))
    assert not git(ref.parent, "status", "--porcelain")
    print(
        "✓ A passing result for superseded input was rejected. No original checkout received build products."
    )
    # The normal (no overrides) cache must also work for nested packages and worktrees.
    os.environ.pop("PECKISH_HOME")
    first = run(ref, "build", "--build-tests", "-v", PECKISH_KEEP="1")
    assert "starting a fresh build" in first
    exported = Path(run(ref, "products").strip())
    assert any(exported.glob("*.xctest")), "The fresh test bundle was not exported"
    second = run(b, "test", "-v", expected="worker-two", PECKISH_KEEP="1")
    assert "EXECUTED worker-two" in second and "similar saved build" in second
    pool = run(ref, "pool")
    location = Path(pool.splitlines()[0].removeprefix("Cache ")).resolve()
    assert location.is_relative_to(ref.parent / ".git" / "peckish")
    assert "1 saved SwiftPM build" in pool
    assert "EXECUTED worker-one" in run(ref, "test", PECKISH_KEEP="1")
    unsupported = c / "Sources" / "Core" / "Symbolic.swift"
    unsupported.symlink_to(c / SOURCE)
    assert "symbolic input" in run(c, "build", code=2)
    assert not git(ref.parent, "status", "--porcelain")
    print(
        "✓ The default Git-local pool shared builds, evicted old state and rejected a symbolic input."
    )


if __name__ == "__main__":
    if not TOOL.exists():
        raise SystemExit("Run ./build.sh first.")
    with tempfile.TemporaryDirectory(prefix="peckish-real-") as home:
        os.environ["PECKISH_HOME"] = str(Path(home).resolve() / "shared")
        test(Path(home).resolve())
    print("Build smoke test passed.")
