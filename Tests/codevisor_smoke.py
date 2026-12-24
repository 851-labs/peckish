#!/usr/bin/env python3
"""Check Codevisor-specific edge cases with tiny Node fixtures and real SwiftPM tests.

The separate codevisor_bench.py harness exercises the upstream scripts from Git.
"""

import fcntl
import os
import tempfile
from pathlib import Path

from integration_smoke import CLIENT, FILES, PACKAGE, SOURCE, git, invoke

CHECK = """
const args = process.argv.slice(2)
if (args.includes("--dry-run")) {
  if (!args.includes("--lanes=swift")) process.exit(10)
  const policy = process.env.NATIVE_DECISION
  if (policy === "unchanged") console.log("  skip swift:test  (unchanged)")
  else if (policy === "unknown") console.log("  run  node scripts/test-swift.mjs --custom  (script)")
  else if (policy === "hardware") console.log("  run  node scripts/test-swift.mjs  (hardware)")
  else console.log("  run  node scripts/test-swift.mjs --skip-hardware-codec-tests  (source)")
} else {
  if (!args.includes("--lanes=swift-style") || process.cwd() !== process.env.CALLER) process.exit(11)
  console.log("STYLE HERE")
  if (process.env.BAD_STYLE) process.exit(12)
}
"""

RUN = """
import { spawnSync } from "node:child_process"
import { existsSync, readFileSync } from "node:fs"

const args = process.argv.slice(2)
if (process.cwd() === process.env.CALLER) process.exit(13)
if (readFileSync("link/identity", "utf8") !== "inside") process.exit(14)
if (existsSync("only-in-first") !== (process.env.OLD_FILE === "yes")) process.exit(15)
if (args.slice(-2).join(" ") !== "-j 2") process.exit(16)
console.log("WORKER FLAGS " + args.join(" "))
if (!process.env.EMPTY) {
  const result = spawnSync("swift", ["test", "--package-path", "packages/swift",
    "--disable-xctest", ...args.slice(-2)], { stdio: "inherit" })
  process.exit(result.status ?? 1)
}
"""


def exercise(work):
    a, b = work / "first", work / "second"
    pkg = Path("packages/swift")
    files = {pkg / name: value for name, value in FILES.items()}
    files.update(
        {
            "scripts/check.mjs": CHECK,
            "scripts/test-swift.mjs": RUN,
            pkg / "main-serial-executor-suites.json": "[]\n",
            "linked-files/identity": "inside",
        }
    )
    for path, text in files.items():
        file = a / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    (a / "link").symlink_to("linked-files", target_is_directory=True)
    git(a, "init", "-q")
    git(a, "add", ".")
    git(a, "commit", "-qm", "Private runner fixture")
    git(a, "worktree", "add", "--detach", "-q", str(b), "HEAD")
    env = dict(
        os.environ,
        PECKISH_WORKERS="1",
        PECKISH_JOBS="2",
        PECKISH_BUDGET="4",
        PECKISH_SCHEDULER_DIR=str(work / "schedule"),
        PK_EXPECTED="red-A",
    )
    env.pop("PECKISH_HOME", None)

    def run(root, *args, code=0, **extra):
        cfg = dict(env, CALLER=str(root))
        cfg.update(extra)
        return invoke(root, cfg, "codevisor", *args, code=code)

    (a / pkg / CLIENT).write_text(FILES[CLIENT].replace("-A", "-B"))
    (b / pkg / SOURCE).write_text(FILES[SOURCE].replace("red", "green"))
    assert "planner skipped" in run(a, NATIVE_DECISION="unchanged")
    assert "Unrecognized" in run(a, code=2, NATIVE_DECISION="unknown")
    assert "WORKER FLAGS" not in run(a, code=12, BAD_STYLE="1")
    out = run(a, PK_EXPECTED="red-B")
    assert "STYLE HERE" in out and "WORKER FLAGS --skip-hardware-codec-tests -j 2" in out
    assert "1/3 test targets" in out and "RAN-CLIENT red-B" in out
    assert "RAN-SHARED" not in out and "RAN-OTHER" not in out
    (a / "only-in-first").write_text("removed when switching clients\n")
    out = run(a, "--tests-only", OLD_FILE="yes", PK_EXPECTED="red-B")
    assert "STYLE HERE" not in out and "3/3 test targets" in out and "RAN-OTHER" in out
    out = run(b, PK_EXPECTED="green-A")
    assert "incremental" in out and "RAN-CLIENT green-A" in out
    assert "RAN-SHARED green" in out and "RAN-OTHER" not in out
    out = run(b, NATIVE_DECISION="hardware", PK_EXPECTED="green-A")
    assert "WORKER FLAGS -j 2" in out and "3/3 test targets" in out and "RAN-OTHER" in out
    assert "no completed Swift tests" in run(b, code=4, EMPTY="yes")
    out = run(b, "--full", PK_EXPECTED="green-A")
    assert "cold" in out and "RAN-OTHER" in out
    # Block worker 1 while the other checkout is admitted to worker 2.
    # Once both workers are idle, its second edit must stay on worker 2.
    (a / "only-in-first").unlink()
    (first,) = (a / ".git/peckish/v1").glob("*/worker-1.lock")
    with first.open("r+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        initial = run(a, PECKISH_WORKERS="2", PK_EXPECTED="red-B")
        assert "worker-2 · cold" in initial
    (a / pkg / CLIENT).write_text(FILES[CLIENT].replace("-A", "-C"))
    again = run(a, PECKISH_WORKERS="2", PK_EXPECTED="red-C")
    assert "worker-2 · incremental · 1 file" in again and "RAN-CLIENT red-C" in again
    other = run(b, "--full", PECKISH_WORKERS="2", PK_EXPECTED="green-A")
    assert "worker-1 · incremental · 0 files" in other and "RAN-CLIENT green-A" in other
    with first.open("r+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        fallback = run(b, "--full", PECKISH_WORKERS="2", PK_EXPECTED="green-A")
        assert "worker-2 · incremental" in fallback and "RAN-CLIENT green-A" in fallback
    print(
        "✓ The free worker accepted a new checkout. Repeated edits returned to its own warm worker."
    )
    for root in [a, b]:
        assert (root / pkg / "Package.swift").read_text() == PACKAGE
        assert not (root / pkg / ".build").exists()
    (b / "external-link").symlink_to("../first")
    assert "outside" in run(b, code=2)
    print(
        "✓ Codevisor policy, style failures, hardware selection, cross-worktree updates, symlinks, empty results and cold recovery."
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="peckish-runner-") as tmp:
        exercise(Path(tmp).resolve())
