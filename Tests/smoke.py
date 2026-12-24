#!/usr/bin/env python3
"""Exercise the release binary with two disposable worktrees and a nested Swift package."""

import concurrent.futures
import json
from pathlib import Path
import signal
import subprocess
import tempfile
import time

TOOL = Path(__file__).resolve().parents[1] / "peckish"
ORIGINAL = "enum Fruit { static func count(_ name: String) -> Int { name.count } }\n"
CALLER = 'func basket() -> Int { Fruit.count("pear") }\n'
PLATFORMS = """#if os(macOS)
#if DEBUG
func activeApple() -> Int { 17 }
#else
func productionApple() -> Int { 18 }
#endif
#elseif os(iOS)
func phoneApple() -> Int { 19 }
#else
func otherApple() -> Int { 20 }
#endif
"""
MANIFEST = """// swift-tools-version: 6.1
import PackageDescription
let package = Package(name: "FruitKit", targets: [.target(name: "FruitKit")])
"""
SRC = Path("Sources/FruitKit")
A, B = SRC / "Count.swift", SRC / "Use.swift"


def run(cwd, *cmd, **kw):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=100, text=True, **kw)


def git(cwd, *args):
    p = run(
        cwd,
        "git",
        "-c",
        "user.name=Peckish",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
        *args,
    )
    assert p.returncode == 0, p.stderr
    return p.stdout


def expect(cwd, expected, code, command="check"):
    r = run(cwd, TOOL, command, "--json")
    obj = json.loads(r.stdout)
    assert (obj["status"], r.returncode) == (expected, code), (r, obj)
    assert obj["buildVerified"] is False
    return obj


def test(root):
    repo = root / "reference"
    base = repo / "nested" / "FruitKit"
    (base / SRC).mkdir(parents=True)
    (base / "Package.swift").write_text(MANIFEST)
    (base / SRC / "Platform.swift").write_text(PLATFORMS)
    (base / A).write_text(ORIGINAL)
    (base / B).write_text(CALLER)
    (base / ".gitignore").write_text(".build/\n.swiftpm/\n")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture")
    for d in ["a", "b"]:
        git(repo, "worktree", "add", "-q", "--detach", str(root / d), "HEAD")
    a, b = [root / d / "nested" / "FruitKit" for d in ("a", "b")]
    expect(a, "unavailable", 2, "status")
    log = root / "server.log"
    with log.open("w") as out:
        server = subprocess.Popen(
            [TOOL, "serve", "--target", "FruitKit"], cwd=base, stdout=out, stderr=out
        )
    try:
        end = time.monotonic() + 90
        while "Peckish ready" not in log.read_text():
            assert server.poll() is None and time.monotonic() < end, log.read_text()[-1800:]
            time.sleep(0.08)
        expect(a, "ready", 0, "status")
        assert run(b, TOOL, "serve", "--target", "FruitKit").returncode == 2
        expect(a, "needs_build", 2)
        platform = a / SRC / "Platform.swift"
        platform.write_text(PLATFORMS.replace("17", "24"))
        expect(a, "no_issues_in_scope", 0)
        platform.write_text(PLATFORMS.replace("17", "peckishBadOnMac"))
        assert "peckishBadOnMac" in expect(a, "issues", 1)["diagnostics"][0]["message"]
        for value in ("18", "19", "20"):
            platform.write_text(PLATFORMS.replace(value, "peckishOtherPlatform"))
            assert "inactive" in expect(a, "needs_build", 2)["detail"]
        platform.write_text(PLATFORMS)
        print("✓ Checked nested Debug and platform branches. Flagged inactive edits.")
        changed = ORIGINAL.replace("name.count", "name.utf8.count")
        (a / A).write_text(changed)
        (b / A).write_text(ORIGINAL.replace("name.count", "peckishBad42(name)"))
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            checks = [
                pool.submit(expect, *((a, "no_issues_in_scope", 0) if i % 2 else (b, "issues", 1)))
                for i in range(12)
            ]
            replies = [job.result() for job in checks]
        assert all("peckishBad42" in r["diagnostics"][0]["message"] for r in replies[::2])
        assert len(set(r["snapshot"] for r in replies)) == 2
        print("✓ Shared session kept 12 conflicting requests separate.")
        renamed = ORIGINAL.replace("func count", "func tally")
        (a / A).write_text(renamed)
        git(a, "add", str(A))
        scope = expect(a, "issues", 1)
        assert any(d["path"] == str(B) and "count" in d["message"] for d in scope["diagnostics"]), (
            scope
        )
        failed = run(a, "xcrun", "swift", "build", "-j", "2", "--target", "FruitKit")
        assert failed.returncode != 0 and "Use.swift" in failed.stderr + failed.stdout
        (a / B).write_text(CALLER.replace("Fruit.count", "Fruit.tally"))
        both = expect(a, "needs_build", 2)
        assert not both["diagnostics"] and set(both["probed"]) == {str(A), str(B)}
        git(a, "add", str(B))
        git(a, "commit", "-qm", "rename both")
        assert not expect(a, "needs_build", 2)["diagnostics"]
        assert run(a, "xcrun", "swift", "build", "-j", "2", "--target", "FruitKit").returncode == 0
        print(
            "✓ Found an unchanged broken caller, confirmed by SwiftPM. A two-file fix built successfully."
        )
        (b / A).write_text(changed)
        expect(b, "no_issues_in_scope", 0)
        extra = b / SRC / "New.swift"
        extra.write_text("let extra = 42\n")
        expect(b, "needs_build", 2)
        extra.unlink()
        (b / "Package.swift").write_text(MANIFEST + "\n")
        expect(b, "needs_build", 2)
        (b / "Package.swift").write_text(MANIFEST)
        (b / B).unlink()
        expect(b, "needs_build", 2)
        (b / B).write_text(CALLER)
        # Freeze our own private test server so the client snapshots its edit
        # before we change the worktree. Never signal another process.
        server.send_signal(signal.SIGSTOP)
        try:
            client = subprocess.Popen(
                [TOOL, "check", "--json"], cwd=b, stdout=subprocess.PIPE, text=True
            )
            time.sleep(0.65)
            assert client.poll() is None
            (b / A).write_text(ORIGINAL.replace("name.count", "42"))
        finally:
            server.send_signal(signal.SIGCONT)
        stdout = client.communicate(timeout=60)[0]
        stale = json.loads(stdout)
        assert (
            client.returncode == 3 and stale["status"] == "superseded" and not stale["diagnostics"]
        ), stale
        print("✓ Declined new files, missing files and manifest changes. Discarded a stale result.")
        assert (base / A).read_text() == ORIGINAL and (base / B).read_text() == CALLER
        assert not (b / ".build").exists()
        assert not git(repo, "status", "--porcelain")
        expect(b, "stopped", 0, "stop")
        assert server.wait(timeout=10) == 0
        expect(b, "unavailable", 2, "status")
    except Exception:
        print(log.read_text()[-1200:])
        raise
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == "__main__":
    assert TOOL.exists(), "Run ./build.sh first."
    with tempfile.TemporaryDirectory(prefix="peckish smoke ") as tmp:
        test(Path(tmp).resolve())
    print("Peckish smoke test passed.")
