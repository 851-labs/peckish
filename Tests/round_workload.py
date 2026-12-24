#!/usr/bin/env python3
"""Four revisions of 20 distinct changes in disposable Codevisor Git worktrees."""

import csv
import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path

from codevisor_bench import CONTROL, MARKER, cmd, digest, root_for, verify, write_csv
from codevisor_changes import CASES, REVISION, edit, manifest

ROUNDS = ("a", "b", "c", "d")
AGENTS = range(1, 21)


def worktree(lab, i):
    ref = lab / "cv"
    destination = lab / "wt" / f"w{i:02}"
    assert not destination.exists() and cmd(ref, "git", "rev-parse", "HEAD") == REVISION
    assert not cmd(ref, "git", "status", "--porcelain")
    args = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "worktree",
        "add",
        "--quiet",
        "--detach",
    ]
    if sys.platform == "darwin" and not os.getenv("PECKISH_REGULAR_CHECKOUT"):
        # These are independent regular files. Clone only tracked sources, never
        # SwiftPM state, check receipts, generated files, dependencies or indexes.
        subprocess.run(
            [*args, "--no-checkout", destination, REVISION], check=True, cwd=ref
        )
        clone = ctypes.CDLL(None, use_errno=True).clonefile
        clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ref).split(b"\0")
        made = set()
        for name in names[:-1]:
            path = os.fsdecode(name)
            src, dst = ref / path, destination / path
            if dst.parent not in made:
                dst.parent.mkdir(parents=True, exist_ok=True)
                made.add(dst.parent)
            if src.is_symlink():
                dst.symlink_to(os.readlink(src))
            elif src.is_dir():
                # Uninitialized Git submodules have no checkout contents.
                assert path.startswith(".repos/") and not any(src.iterdir())
                dst.mkdir()
            elif clone(os.fsencode(src), os.fsencode(dst), 1):
                raise OSError(ctypes.get_errno(), path)
        subprocess.run(["git", "read-tree", "HEAD"], cwd=destination, check=True)
    else:
        subprocess.run([*args, destination, REVISION], cwd=ref, check=True)
    assert not cmd(destination, "git", "status", "--porcelain")
    (destination / "node_modules").mkdir(exist_ok=True)
    (destination / "node_modules/.bin").symlink_to(
        ref / "node_modules/.bin", target_is_directory=True
    )
    return destination


def change(i, phase):
    module, name, expression, sample, expected = CASES[i - 1]
    fallback = f"empty-{i:02}"
    params = "_ value: String"
    extra = ""
    label = ""
    case = json.dumps(sample, ensure_ascii=False)
    original = json.dumps(expected, ensure_ascii=False)
    if phase == "b":
        # Body-only edit and a new boundary assertion.
        case = '""'
        expected = fallback
    if phase in ("c", "d"):
        # Normalize leading whitespace and exercise the behavior in the test.
        extra = "    let value = String(value.drop(while: { $0.isWhitespace }))\n"
        case = json.dumps("   " + sample, ensure_ascii=False)
    if phase == "d":
        # Change the signature as well as the body and test call site.
        params += ', label: String = ""'
        case += ', label: "result="'
        label = "label + "
        expected = "result=" + expected
    marker = f"PECKISH-WITNESS-{i:02}-{phase}"
    code = f"""enum {name} {{
  static func resolve({params}) -> String {{
{extra}    guard !value.isEmpty else {{ return "{fallback}" }}
    return {label}({expression})
  }}
}}
"""
    tests = f'''import Testing

@testable import {module}

struct {name}Tests {{
  @Test @MainActor
  func resolvesExample() {{
    let result = {name}.resolve({case})
    #expect(result == {json.dumps(expected, ensure_ascii=False)})
    #expect({name}.resolve({json.dumps(sample, ensure_ascii=False)}) == {original})
    print("{marker} " + result)
  }}
}}
'''
    return code, tests, marker + " " + expected


def get(lab):
    with (lab / "rounds.csv").open() as f:
        rows = list(csv.DictReader(f))
    items = {(r["round"], int(r["agent"])): r for r in rows}
    assert set(items) == {(r, i) for r in ROUNDS for i in AGENTS}
    assert len({r["source_sha256"] for r in rows}) == 80
    assert len({r["test_sha256"] for r in rows}) == 80
    return items


def install(lab, item, check=True):
    i = int(item["agent"])
    p = root_for(lab, i)
    stage = lab / "edits" / item["round"] / f"{i:02}"
    for kind in ("production", "test"):
        path = p / item[kind]
        src = stage / path.name
        assert path.is_file() and path.resolve() == path and path.is_relative_to(p)
        assert (
            digest(src)
            == item["source_sha256" if kind == "production" else "test_sha256"]
        )
        if path.read_bytes() != src.read_bytes():
            path.write_bytes(src.read_bytes())
    if check:
        verify(p, item)
    return p


def prepare(lab):
    assert not (lab / MARKER).exists()
    ref = lab / "cv"
    graph = manifest(ref)
    (lab / "wt").mkdir(exist_ok=True)
    (lab / "edits").mkdir()
    all_rows = []
    for i in AGENTS:
        p = worktree(lab, i)
        module, name, first, files = edit(p, i, graph)
        for phase in ROUNDS:
            marker = first
            if phase != "a":
                code, tests, marker = change(i, phase)
                (p / files[0]).write_text(code)
                (p / files[1]).write_text(tests)
            subprocess.run(
                ["swift", "format", "format", "--in-place", *files], cwd=p, check=True
            )
            subprocess.run(
                ["swift", "format", "lint", "--strict", *files], cwd=p, check=True
            )
            stage = lab / "edits" / phase / f"{i:02}"
            stage.mkdir(parents=True)
            for path in files:
                (stage / Path(path).name).write_bytes((p / path).read_bytes())
            item = {
                "agent": i,
                "round": phase,
                "module": module,
                "feature": name,
                "witness": marker,
                "production": files[0],
                "test": files[1],
                "source_sha256": digest(p / files[0]),
                "test_sha256": digest(p / files[1]),
            }
            all_rows.append(item)
        install(lab, all_rows[-len(ROUNDS)])
        dry = cmd(p, *CONTROL, "--dry-run")
        assert "node scripts/test-swift.mjs --skip-hardware-codec-tests" in dry
        print("prepared", i, module, flush=True)
    write_csv(lab / "rounds.csv", all_rows)
    get(lab)
    (lab / MARKER).write_text(REVISION)


if __name__ == "__main__":
    prepare(Path(sys.argv[1]).resolve())
