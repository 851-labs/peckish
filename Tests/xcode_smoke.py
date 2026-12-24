#!/usr/bin/env python3
"""Local XCTest, cross-worktree compiler reuse, filter and failure checks on macOS."""

from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import time
from smoke import TOOL, git

FIXTURE = Path(__file__).resolve().parent / "NativeFixture"
PROJECT = ["--project", "Ledger.xcodeproj", "--scheme", "Ledger"]
WORKSPACE = ["--workspace", "Suite.xcworkspace", "--scheme", "Ledger"]


def run(where, action, *flags, expected="native-A", selection=PROJECT, success=True):
    env = dict(
        os.environ,
        TEST_RUNNER_PECKISH_EXPECTED=expected,
        PECKISH_WORKERS="2",
        PECKISH_JOBS="4",
        PECKISH_HOME=str(where.parent / "cache"),
    )
    env.pop("PECKISH_COMPILER_CACHE", None)
    start = time.monotonic()
    p = subprocess.run(
        [TOOL, action, *selection, *flags],
        cwd=where,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        errors="replace",
        timeout=240,
    )
    if (p.returncode == 0) != success:
        raise AssertionError((action, flags, p.returncode, p.stdout[-2600:]))
    if action != "products":
        details = re.findall(r"(\d+) hits / (\d+) cacheable tasks", p.stdout)
        tests = len(re.findall(r"Replay cache hit \(in target 'LedgerTests'", p.stdout))
        print(
            f"{where.name} {action} exit {p.returncode} in {time.monotonic() - start:.2f}s"
            f" cache {details} test target replays {tests}",
            flush=True,
        )
    return p.stdout


def exercise(home):
    a, b, c = [home / s for s in ("A", "B", "C")]
    shutil.copytree(FIXTURE, a)
    workspace = a / "Suite.xcworkspace" / "contents.xcworkspacedata"
    workspace.parent.mkdir()
    workspace.write_text(
        '<Workspace version="1.0"><FileRef location="group:Ledger.xcodeproj"></FileRef></Workspace>\n'
    )
    git(a, "init", "-q")
    git(a, "add", ".")
    git(a, "commit", "-qm", "Native test fixture")
    for w in (b, c):
        git(a, "worktree", "add", "-q", "--detach", str(w), "HEAD")
    file = b / "Ledger" / "Identity.swift"
    file.write_text(file.read_text().replace("native-A", "native-B"))
    first = run(a, "test", "-v")
    assert "WITNESS made by native-A" in first
    second = run(b, "test", "-v", "--only-testing", "LedgerTests/ReceiptTests", expected="native-B")
    assert "WITNESS made by native-B" in second
    identical = run(c, "test", "-v")
    assert "WITNESS made by native-A" in identical
    assert re.search(r"[1-9]\d* hits / \d+ cacheable tasks", second), (
        "No Xcode cache sharing reported"
    )
    assert "Replay cache hit (in target 'LedgerTests'" in second, "No test target cache hits"
    # A cached build must still run a fresh XCTest with the caller's environment.
    failed = run(b, "test", expected="deliberately-wrong", success=False)
    assert "WITNESS made by native-B" in failed and "XCTAssertEqual failed" in failed
    empty = run(a, "test", "--only-testing", "LedgerTests/MissingTest", success=False)
    assert "No tests ran" in empty or "not a part of" in empty or "error:" in empty, empty[-1200:]
    run(a, "build")
    assert (Path(run(a, "products").strip()) / "Ledger.framework" / "Ledger").exists()
    run(c, "build", "--build-tests", selection=WORKSPACE)
    assert (Path(run(c, "products", selection=WORKSPACE).strip()) / "LedgerTests.xctest").exists()
    assert not git(a, "status", "--porcelain")
    assert git(b, "status", "--porcelain").strip() == "M Ledger/Identity.swift"
    assert not git(c, "status", "--porcelain")
    print("Xcode smoke test passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="peckish-xcode-") as tmp:
        exercise(Path(tmp).resolve())
