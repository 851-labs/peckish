#!/usr/bin/env python3
"""Prove cache invalidation, identical work, actual executions and local placement."""

import fcntl
import json
import os
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from build_smoke import BODY, MANIFEST, SOURCE, TEST
from codevisor_smoke import CHECK, RUN
from integration_smoke import CLIENT, FILES, invoke
from smoke import git


def pair(work, files):
    a, b = work / "first", work / "second"
    for name, data in files.items():
        path = a / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    git(a, "init", "-q")
    git(a, "add", ".")
    git(a, "commit", "-qm", "Cache regression fixture")
    git(a, "worktree", "add", "-q", "--detach", str(b), "HEAD")
    env = dict(
        os.environ,
        PECKISH_HOME=str(work / "cache"),
        PECKISH_WORKERS="2",
        PECKISH_BUDGET="4",
        PECKISH_JOBS="2",
        PECKISH_SCHEDULER_DIR=str(work / "scheduler"),
    )
    for k in (
        "PECKISH_REHASH",
        "PECKISH_ARTIFACTS",
        "PECKISH_NO_GRAPH_CACHE",
        "PECKISH_LOCATION",
    ):
        env.pop(k, None)
    return a, b, env


def swiftpm(work):
    a, b, env = pair(
        work,
        {
            "Package.swift": MANIFEST,
            SOURCE: BODY,
            "Sources/Show/main.swift": 'import Core\nprint("id=" + identity())\n',
            "Tests/CoreTests/Identity.swift": TEST,
            ".gitignore": ".build/\n.swiftpm/\n",
        },
    )
    args = ["build", "--product", "print-agent"]
    assert "evaluated" in invoke(a, env, "plan")
    assert "Graph · hit" in invoke(b, env, "plan")
    (entry,) = (work / "cache").glob("v1/*/graphs/*.json")
    entry.write_text("damaged")
    assert "evaluated" in invoke(b, env, "plan")
    (a / "Package.swift").write_text(MANIFEST.replace("Roster", "Roster2"))
    assert "evaluated" in invoke(a, env, "plan")
    (a / "Package.swift").write_text(
        MANIFEST.replace(
            "import PackageDescription", "import PackageDescription\nimport Foundation"
        ).replace(
            '"Roster"', 'ProcessInfo.processInfo.environment["ROSTER"] ?? "Roster"'
        )
    )
    assert "uncached manifest" in invoke(a, env, "plan")
    (a / "Package.swift").write_text(MANIFEST)
    print(
        "✓ Persisted a shared manifest graph, rejected corruption, invalidated edits and bypassed a dynamic manifest.",
        flush=True,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda p: invoke(p, env, *args), [a, b]))
    assert sum("Artifact stored" in s for s in results) == 1, results
    assert sum("Artifact hit" in s for s in results) == 1, results
    assert sum("Build complete!" in s for s in results) == 1, results
    assert any("Joined" in s for s in results)

    def product(p):
        return Path(invoke(p, env, "products").strip()) / "print-agent"

    def execute(p):
        return subprocess.check_output([product(p)], text=True).strip()

    assert execute(a) == execute(b) == "id=worker-one"
    product(b).write_bytes(b"client damaged its export")
    assert "Artifact hit" in invoke(b, env, *args)
    assert execute(b) == "id=worker-one"
    (stored,) = (work / "cache").glob("v1/*/products-cas/blobs/*/print-agent")
    stored.write_bytes(b"bad")
    out = invoke(b, env, *args)
    assert (
        "Artifact invalid" in out
        and "Build complete!" in out
        and execute(b) == "id=worker-one"
    ), out
    assert "Artifact hit" in invoke(a, env, *args)
    print(
        "✓ Two simultaneous builds compiled once. A modified export stayed private and corrupt cached bytes forced a real build.",
        flush=True,
    )
    path = a / SOURCE
    old = path.stat()
    path.write_text(BODY.replace("one", "new"))
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    out = invoke(a, env, *args)
    assert (
        "Artifact hit" not in out
        and "1 source reads" in out
        and execute(a) == "id=worker-new"
    ), out
    assert execute(b) == "id=worker-one"
    path.write_text(BODY)
    assert "Artifact hit" in invoke(a, env, *args)
    x = dict(env, PECKISH_ARTIFACTS="off", PECKISH_EXPECTED="worker-one")
    assert "Location · local" in invoke(a, x, "test", "--location", "local")
    assert "Location · local" in invoke(a, x, "test")
    assert "Location · shared" in invoke(a, x, "test", "--location", "shared")
    out = invoke(a, dict(x, PECKISH_EXPECTED="deliberate"), "test", code=1)
    assert "EXECUTED worker-one" in out
    assert "local or shared" in invoke(a, env, "build", "--location", "wrong", code=2)
    print(
        "✓ Same-size edits with restored mtime, rollback, local auto-selection and fresh test failures.",
        flush=True,
    )


def codevisor(work):
    # Force the two independent branches to overlap. A serial implementation
    # would time out at the handshake before it reaches the Swift runner.
    style = """if (process.env.RENDEZVOUS) {
      const { existsSync } = await import("node:fs")
      const end = Date.now()+25000
      while (!existsSync(process.env.RENDEZVOUS) && Date.now()<end)
        await new Promise(resolve => setTimeout(resolve, 20))
      if (!existsSync(process.env.RENDEZVOUS)) process.exit(66)
    }"""
    check = CHECK.replace(
        'console.log("STYLE HERE")', style + '\nconsole.log("STYLE HERE")'
    )
    runner = RUN.replace(
        'if (readFileSync("link/identity", "utf8") !== "inside") process.exit(14)',
        'if (process.env.RENDEZVOUS) (await import("node:fs")).writeFileSync(process.env.RENDEZVOUS,"swift")',
    )
    package = Path("packages/swift")
    files = {package / name: data for name, data in FILES.items()}
    files.update(
        {
            "scripts/check.mjs": check,
            "scripts/test-swift.mjs": runner,
            package / "main-serial-executor-suites.json": "[]\n",
        }
    )
    a, b, env = pair(work, files)

    def run(root, *args, code=0, **extra):
        e = dict(env, CALLER=str(root), PK_EXPECTED="red-B")
        e.update(extra)
        return invoke(root, e, "codevisor", *args, code=code)

    for root in (a, b):
        (root / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-B"))
    skip = run(a, "--full", NATIVE_DECISION="unchanged")
    assert "No build worker requested" in skip and "worker-1" not in skip
    out = run(
        a,
        "--force",
        "--full",
        NATIVE_DECISION="unchanged",
        RENDEZVOUS=str(work / "running"),
    )
    assert "STYLE HERE" in out and "RAN-CLIENT" in out and "3/3 test targets" in out
    assert "Task · publish" in out and "Location · shared" in out
    assert (work / "running").read_text() == "swift"
    print(
        "✓ A safe skip bypassed admission. --force ran real Swift tests while style waited for the runner.",
        flush=True,
    )

    # Identical requests must not choose two cold workers or cache test passes.
    (active_db,) = (work / "cache").glob(
        "v1/*/worker-1/codevisor/workspace/packages/swift/.build/out/Intermediates.noindex/XCBuildData/build.db"
    )
    # A metadata-only update is a revalidation, not corruption.
    subprocess.run(
        ["/usr/bin/xattr", "-w", "com.peckish.metadata-test", "changed", active_db],
        check=True,
    )

    def execute(p):
        return run(p, "--full")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(execute, [a, b]))
    assert all("RAN-CLIENT red-B" in s for s in results)
    assert all("worker-1 · incremental" in s for s in results), results
    assert "exact snapshot" in "".join(results), results
    assert any("Joined" in s for s in results), results
    (b / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-C"))
    other = run(b, "--full", PK_EXPECTED="red-C")
    (a / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-D"))
    returned = run(a, "--full", PK_EXPECTED="red-D")
    assert "RAN-CLIENT red-D" in returned and "RAN-CLIENT red-C" in other
    assert "1 source reads" in returned and "1 files updated" in returned, returned
    assert "0 worker reads" in returned, returned
    print(
        "✓ Identical worktrees shared compilation state, executed tests twice and re-read only the changed source.",
        flush=True,
    )
    # Make a distinct third state on a forced single lane. Restore an old
    # checkpoint, then damage that checkpoint and check for a conservative miss.
    single = {"PECKISH_WORKERS": "1"}
    (b / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-E"))
    out = run(b, "--full", PK_EXPECTED="red-E", **single)
    assert "forked build" in out or "resumed worktree" in out, out
    (a / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-F"))
    out = run(a, "--full", PK_EXPECTED="red-F", **single)
    assert "resumed worktree" in out, out
    (db,) = (work / "cache").glob(
        "v1/*/worker-1/codevisor/snapshots/*/out/Intermediates.noindex/XCBuildData/build.db"
    )
    old = db.stat()
    with db.open("r+b") as stream:
        first = stream.read(1)[0]
        stream.seek(0)
        stream.write(bytes([first ^ 1]))
    os.utime(db, ns=(old.st_atime_ns, old.st_mtime_ns))
    (b / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-G"))
    out = run(b, "--full", PK_EXPECTED="red-G", **single)
    assert "Ignored damaged snapshot" in out and "RAN-CLIENT red-G" in out, out
    print(
        "✓ A returning worktree resumed its own products. Replaced build databases were discarded.",
        flush=True,
    )
    failed = run(b, "--full", PK_EXPECTED="broken", code=1, **single)
    assert "RAN-CLIENT red-G" in failed and "Task · publish" not in failed
    recovered = run(a, "--full", PK_EXPECTED="red-F", **single)
    assert "recovered worktree" in recovered and "RAN-CLIENT red-F" in recovered, (
        recovered
    )
    print(
        "✓ A failed live build left the other worktree’s successful checkpoint usable.",
        flush=True,
    )

    # A normal assertion after a successful compile may keep one private
    # retry. It cannot publish an action, skip the next test or change owners.
    def fail_test():
        text = run(a, "--full", PK_EXPECTED="deliberate", code=1, **single)
        assert (
            "keeping compiled products private" in text and "Task · publish" not in text
        ), text
        assert "RAN-CLIENT red-F" in text
        (retry,) = (work / "cache").glob(
            "v1/*/worker-1/codevisor/private-retry/owner.json"
        )
        assert not (retry.parent.parent / "active.json").exists()
        assert not (retry.parent.parent / "context").exists()
        assert not (
            retry.parent.parent / "workspace/packages/swift/.build/out/Products"
        ).exists()
        return text, retry

    _, retry = fail_test()
    assert "private retry" in fail_test()[0]
    passed = run(a, "--full", PK_EXPECTED="red-F", **single)
    assert (
        "incremental" in passed
        and "private retry" in passed
        and "RAN-CLIENT red-F" in passed
    )
    assert "Task · publish" in passed and not retry.exists()
    assert "exact snapshot" in run(a, "--full", PK_EXPECTED="red-F", **single)
    fail_test()
    mark = retry.read_bytes()
    (b / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-F"))
    foreign = run(b, "--full", PK_EXPECTED="red-F", **single)
    assert (
        "private retry" not in foreign
        and "RAN-CLIENT red-F" in foreign
        and retry.read_bytes() == mark
    )
    (b / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-K"))
    assert "RAN-CLIENT red-K" in run(b, "--full", PK_EXPECTED="red-K", **single)
    resumed = run(a, "--full", PK_EXPECTED="red-F", **single)
    assert (
        "private retry" in resumed
        and "RAN-CLIENT red-F" in resumed
        and not retry.exists()
    )
    fail_test()
    db = retry.parent / "out/Intermediates.noindex/XCBuildData/build.db"
    db.write_bytes(b"damaged")
    repaired = run(a, "--full", PK_EXPECTED="red-F", **single)
    assert "private retry" not in repaired and "RAN-CLIENT red-F" in repaired
    fail_test()
    (a / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-H"))
    changed = run(a, "--full", PK_EXPECTED="red-H", **single)
    assert "private retry" not in changed and "RAN-CLIENT red-H" in changed
    (a / package / CLIENT).write_text("let broken =\n")
    error = run(a, "--full", code=1, **single)
    assert "keeping compiled products" not in error and not retry.exists()
    print(
        "✓ Test-only failures retried privately. Changed inputs, a damaged database, a different owner and a compile error all missed.",
        flush=True,
    )

    # Real, queued request. Keep two clients, with A parked and B live.
    # C arrives, A queues behind it, and B is the only idle client.
    c = work / "third"
    git(a, "worktree", "add", "-q", "--detach", str(c), "HEAD")
    cache = work / "pressure"

    def edit(p, identity, keep=2, reserve=0, **extra):
        (p / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-" + identity))
        return run(
            p,
            "--full",
            PK_EXPECTED="red-" + identity,
            PECKISH_HOME=str(cache),
            PECKISH_MIN_FREE_GIB=str(reserve),
            PECKISH_KEEP=str(keep),
            **single,
            **extra,
        )

    assert "RAN-CLIENT red-one" in edit(a, "one")
    assert "forked build" in edit(b, "two")
    (pool,) = (cache / "v1").glob("*")
    # Foundation may spell /private/var as /var. Read the actual owner
    # identifier from the checkpoint that the worker parked for A.
    saved = pool / "worker-1/codevisor/snapshots"
    (first,) = saved.glob("*/ready.json")
    owner = json.loads(first.read_text())["worktree"]
    assert len(owner) == 32 and (pool / (owner + ".lock")).is_file()
    gate = work / "pause"
    with ThreadPoolExecutor(max_workers=2) as queue:
        third = queue.submit(edit, c, "three", PK_BARRIER=str(gate))
        deadline = time.monotonic() + 45
        while not gate.exists() and time.monotonic() < deadline and not third.done():
            time.sleep(0.025)
        assert gate.exists()
        try:
            returning = queue.submit(edit, a, "four")
            with (pool / (owner + ".lock")).open() as marker:
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline:
                    try:
                        fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        break
                    fcntl.flock(marker, fcntl.LOCK_UN)
                    time.sleep(0.025)
                else:
                    raise AssertionError("The returning checkout never queued.")
        finally:
            Path(str(gate) + ".done").touch()
        completed, restored = third.result(), returning.result()
    assert "Evicted Swift state" in completed and "retention limit" in completed
    assert "resumed worktree" in restored and "RAN-CLIENT red-four" in restored
    assert len(list(saved.glob("*/ready.json"))) == 1
    assert "RAN-CLIENT red-five" in edit(c, "five", keep=1)
    assert not list(saved.glob("*/ready.json"))
    print(
        "✓ With three clients and two slots, the queued checkout resumed and the idle checkpoint was evicted. A one-slot cap was enforced.",
        flush=True,
    )

    # Simulate a small dip below the allocation threshold without writing
    # dummy data or changing the system. Allow for concurrent disk activity.
    assert "forked build" in edit(a, "six")
    gib = 1024**3
    threshold = int(shutil.disk_usage(work).free / gib) + 2
    if 12 <= threshold <= 1024:
        result = edit(c, "seven", reserve=threshold)
        assert "resumed worktree" in result
        if "Kept recently used or requested Swift state" in result:
            assert "resumed worktree" in edit(a, "eight")
            print(
                "✓ A small free-space dip preserved the last peer. Its next real build resumed.",
                flush=True,
            )


def adaptive(work):
    package = Path("packages/swift")
    check = (
        """
if (process.argv.includes("--lanes=swift-style,swift")) {
  const { mkdirSync, writeFileSync } = await import("node:fs")
  const { spawnSync } = await import("node:child_process")
  console.log("DIRECT CHECK")
  if (process.env.NATIVE_DECISION === "unchanged" || process.env.STALE) process.exit(0)
  const dir = "tmp/build/check"
  mkdirSync(dir, {recursive:true})
  const log = dir+"/swift_test.log"
  if (process.env.NO_TESTS) {
    writeFileSync(log,"Build complete! (1 sec)")
    process.exit(0)
  }
  if (process.env.NATIVE_FAILURE) process.exit(31)
  const r=spawnSync("node",["scripts/test-swift.mjs"])
  writeFileSync(log,Buffer.concat([r.stdout,r.stderr]))
  process.exit(r.status??1)
}
"""
        + CHECK
    )
    runner = """
import { spawnSync } from "node:child_process"
const args=process.argv.slice(2)
const index=args.indexOf("-j")
const limit=index<0?"idle":args[index+1]
if(limit!==process.env.EXPECT_JOBS) {
 console.error("Unexpected job count",limit,"expected",process.env.EXPECT_JOBS)
 process.exit(37)
}
const result=spawnSync("swift",["test","--package-path","packages/swift","--disable-xctest","-j","2"],{stdio:"inherit"})
process.exit(result.status??1)
"""
    files = {package / name: source for name, source in FILES.items()}
    files.update(
        {
            "scripts/check.mjs": check,
            "scripts/test-swift.mjs": runner,
            package / "main-serial-executor-suites.json": "[]\n",
            ".gitignore": "tmp/build/\n",
        }
    )
    a, b, env = pair(work, files)
    env.pop("PECKISH_JOBS")
    env.pop("PECKISH_BUDGET")
    for p in [a, b]:
        (p / package / CLIENT).write_text(FILES[CLIENT].replace("-A", "-B"))

    def run(p, wanted, *args, code=0, **extra):
        e = dict(env, CALLER=str(p), EXPECT_JOBS=wanted, PK_EXPECTED="red-B")
        e.update(extra)
        return invoke(p, e, "codevisor", "--full", *args, code=code)

    assert "native local parallelism" in run(a, "idle", "--location", "local")
    assert "Compiler · 2 jobs" in run(a, "2", PECKISH_JOBS="2")
    cpus = os.cpu_count() or 1
    if cpus > 3:
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(
                    lambda p: run(p, str(cpus // 2), "--location", "local"), [a, b]
                )
            )
        assert all(
            "RAN-CLIENT red-B" in s and "native local parallelism" not in s
            for s in results
        )
    direct = run(a, "idle")
    assert "native local parallelism" in direct and "DIRECT CHECK" in direct
    assert (
        "Graph ·" not in direct and "Plan ·" not in direct and "worker-" not in direct
    )
    assert "RAN-CLIENT red-B" in (a / "tmp/build/check/swift_test.log").read_text()
    assert "planner skipped" in run(a, "idle", NATIVE_DECISION="unchanged")
    assert "No new Swift run" in run(a, "idle", STALE="1", code=4)
    assert "unstable native" in run(a, "idle", NO_TESTS="1", code=4)
    assert "DIRECT CHECK" in run(a, "idle", NATIVE_FAILURE="1", code=31)
    forced = run(a, "idle", "--force")
    assert "RAN-CLIENT red-B" in forced and "DIRECT CHECK" not in forced
    assert not list((work / "scheduler").glob("live-*"))
    assert not list((work / "scheduler").glob("wait-*"))
    assert not list((work / "scheduler").glob("client-*"))
    print(
        "✓ Local CPU reservations respected idle capacity, explicit limits and simultaneous demand.",
        flush=True,
    )
    print(
        "✓ Direct native checks kept skips, live test proof, failures and forced reruns.",
        flush=True,
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="peckish-progressive-") as base:
        root = Path(base).resolve()
        swiftpm(root / "swiftpm")
        codevisor(root / "codevisor")
        adaptive(root / "adaptive")
