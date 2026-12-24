#!/usr/bin/env python3
"""Make an assertion fail after compiling and retry the identical Codevisor input."""

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

from codevisor_bench import MARKER, TOOL, digest, verify, write_csv
from codevisor_changes import REVISION
from object_evidence import objects
from round_bench import clear_receipts, safe_to_run
from round_evidence import failed_attempts, read_json, validate_raw
from round_run import attempt, print_result
from round_workload import get, worktree


def inspect(folder, feature):
    data = {}
    names = {feature + ".o", feature + "Tests.o"}
    for f in folder.rglob("*.o"):
        if f.is_symlink() or not f.is_file():
            continue
        st = f.stat()
        data[str(f.relative_to(folder))] = (
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            digest(f) if f.name in names else "",
        )
    assert {Path(k).name for k, v in data.items() if v[-1]} == names
    return data


def probe(lab, parent, tag, output, agent, index):
    assert (lab / MARKER).read_text().strip() == REVISION
    assert all(re.fullmatch("[a-z0-9_-]+", s) for s in (parent, tag))
    assert 21 <= index <= 99
    trial = lab / "round-runs" / parent
    info = read_json(trial / "settings.json")
    assert info["mode"] == "full" and info["tool_sha256"] == digest(TOOL)
    assert read_json(trial / "complete.json")["successes"] == 80
    assert (trial / "pool/v1").is_dir()
    safe_to_run(lab)
    scratch = lab / "round-runs" / tag
    scratch.mkdir()
    (scratch / "pool").symlink_to(trial / "pool", target_is_directory=True)
    p = worktree(lab, index)
    item = get(lab)["c", agent].copy()
    plan = read_json(lab / "plans" / f"{agent:02}.json")
    for kind in ("production", "test"):
        src = lab / "edits/c" / f"{agent:02}" / Path(item[kind]).name
        target = p / item[kind]
        code = src.read_text()
        if kind == "test":
            code = code.replace(
                "import Testing", "import Foundation\nimport Testing"
            ).replace(
                '    print("PECKISH-WITNESS-',
                '    #expect(ProcessInfo.processInfo.environment["PECKISH_PROBE_OUTCOME"] == "pass")\n    print("PECKISH-WITNESS-',
            )
            assert code.count("PECKISH_PROBE_OUTCOME") == 1
        with target.open("x") as f:
            f.write(code)
    subprocess.run(
        ["swift", "format", "format", "--in-place", item["test"]], cwd=p, check=True
    )
    item["test_sha256"] = digest(p / item["test"])
    rows = []
    for n, outcome in enumerate(("fail", "pass", "pass"), 1):
        verify(p, item)
        clear_receipts(p)
        os.environ["PECKISH_PROBE_OUTCOME"] = outcome
        r = attempt(p, scratch, "full", item, plan, f"assert-{n}", time.monotonic(), n)
        print_result(r)
        verify(p, item)
        rows.append(r)
        write_csv(scratch / "attempts.csv", rows)
        log = (scratch / (r["label"] + ".log")).read_text(errors="replace")
        (worker,) = (trial / "pool").glob(
            "v1/*/worker-" + str(r["worker"]) + "/codevisor"
        )
        slot = worker / "private-retry"
        workspace = worker / "workspace"
        live = workspace / "packages/swift/.build/out"
        if n == 1:
            assert r["status"] == 1 and r["native_build_ok"] and r["marker_ok"]
            assert "recorded an issue at " + Path(item["test"]).name in log
            assert "keeping compiled products private" in log
            assert (
                not (worker / "context").exists()
                and not (worker / "active.json").exists()
            )
            assert not (live / "Products").exists() and (slot / "owner.json").is_file()
            before = inspect(slot / "out/Intermediates.noindex", item["feature"])
            seal = digest(slot / "owner.json")
            continue
        assert rows[0]["worker"] == r["worker"] and r["reason"] == "private retry"
        if not r["problems"]:
            assert validate_raw(scratch, item, r, plan)
            break
        assert r["native_build_ok"] and r["status"] == 1
    assert not r["problems"] and (worker / "context").is_file() and not slot.exists()
    after = objects(workspace)
    base = live / "Intermediates.noindex"
    listed = []
    for name, current in sorted(after.items()):
        old = before.get(name)
        listed.append(
            {
                "object": name,
                "same_identity_size_mtime": old is not None and old[:4] == current[:4],
                "failed_run_digest": old[-1] if old else "",
                "retry_digest": digest(base / name) if old and old[-1] else "",
            }
        )
    feature_objects = [r for r in listed if r["failed_run_digest"]]
    assert len(feature_objects) == 2 and all(
        r["failed_run_digest"] == r["retry_digest"] for r in feature_objects
    )
    output.mkdir(parents=True)
    write_csv(output / "attempts.csv", rows)
    write_csv(output / "failures.csv", failed_attempts(scratch, rows))
    write_csv(output / "objects.csv", listed)
    (output / "test.swift.txt").write_bytes((p / item["test"]).read_bytes())
    summary = {
        "tool_sha256": digest(TOOL),
        "agent": agent,
        "phase": "c",
        "parent": parent,
        "listed_objects": len(listed),
        "same_identity_size_mtime": sum(r["same_identity_size_mtime"] for r in listed),
        "feature_hash_matches": len(feature_objects),
        "private_receipt_sha256": seal,
        "passed": rows[-1]["passed"],
        "skipped": rows[-1]["skipped"],
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", type=Path)
    parser.add_argument("parent")
    parser.add_argument("tag")
    parser.add_argument("output", type=Path)
    parser.add_argument("--agent", type=int, choices=range(1, 21), default=4)
    parser.add_argument("--worktree", type=int, default=23)
    args = parser.parse_args()
    probe(
        args.lab.resolve(),
        args.parent,
        args.tag,
        args.output,
        args.agent,
        args.worktree,
    )
