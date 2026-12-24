#!/usr/bin/env python3
"""Submit identical edits in two real checkouts after the timed runs have finished."""

import argparse
import concurrent.futures as cf
import hashlib
import json
import re
import time
from pathlib import Path

from codevisor_bench import MARKER, TOOL, digest, verify, write_csv
from codevisor_changes import CASES, REVISION
from object_evidence import LOCAL, objects
from round_bench import clear_receipts, safe_to_run
from round_evidence import read_json, validate_raw
from round_run import attempt, print_result
from round_workload import AGENTS, get, worktree


def inspect(root, selected):
    base = root / "packages/swift/.build/out/Intermediates.noindex"
    index = objects(root, selected)
    result = {}
    for key, state in sorted(index.items()):
        obj = base / key
        assert obj.resolve().is_relative_to(base) and not obj.is_symlink()
        sha = hashlib.sha256()
        with obj.open("rb") as f:
            for block in iter(lambda: f.read(2**20), b""):
                sha.update(block)
            st = obj.stat()
        assert (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) == state[:4]
        result[key] = (*state, sha.hexdigest())
    return result


def probe(lab, parent, tag, output, i, twin_index):
    assert (lab / MARKER).read_text().strip() == REVISION
    assert all(re.fullmatch("[a-z0-9_-]+", x) for x in (parent, tag))
    assert 21 <= twin_index < 99
    trial = lab / "round-runs" / parent
    info = read_json(trial / "settings.json")
    mode = info["mode"]
    assert mode in ("full", "affected") and info["rounds"] == "abcd"
    assert read_json(trial / "complete.json")["successes"] == 80
    assert info["tool_sha256"] == digest(TOOL) and info["revision"] == REVISION
    assert (trial / "pool/v1").is_dir()
    safe_to_run(lab)
    scratch = lab / "round-runs" / tag
    scratch.mkdir()
    (scratch / "pool").symlink_to(trial / "pool", target_is_directory=True)
    items = get(lab)
    item = items["c", i]
    plan = read_json(lab / "plans" / f"{i:02}.json")
    a, b = (worktree(lab, n) for n in (twin_index, twin_index + 1))
    for p in (a, b):
        for kind in ("production", "test"):
            src = lab / "edits/c" / f"{i:02}" / Path(item[kind]).name
            with (p / item[kind]).open("xb") as f:
                f.write(src.read_bytes())
        clear_receipts(p)
        verify(p, item)
        assert not (p / "packages/swift/.build").exists()
    # Record the exact source objects already in use before either new
    # checkout submits. The full worker can serve only one writer.
    prior = {}
    ids = {
        hashlib.sha256(str(lab / "wt" / f"w{n:02}").encode()).hexdigest()[:32]: n
        for n in AGENTS
    }
    for d in (trial / "pool").glob("v1/*/worker-*/codevisor"):
        if not (d / "active.json").exists():
            continue
        previous = ids[read_json(d / "active.json")["worktree"]]
        selection = read_json(lab / "plans" / f"{previous:02}.json")["buildTargets"]
        files = inspect(d / "workspace", selection if mode == "affected" else None)
        prior[d.parent.name.split("-")[-1]] = previous, files
        (scratch / f"prior-{previous}.json").write_text(json.dumps(files))
    assert prior

    def run(p):
        r = attempt(p, scratch, mode, item, plan, "duplicate-" + p.name, start)
        print_result(r)
        assert not r["problems"], r["problems"]
        (root,) = (trial / "pool").glob(
            "v1/*/worker-" + str(r["worker"]) + "/codevisor/workspace"
        )
        bundle = inspect(root, plan["buildTargets"] if mode == "affected" else None)
        (scratch / (p.name + ".objects.json")).write_text(json.dumps(bundle))
        verify(p, item)
        return r, bundle

    with cf.ThreadPoolExecutor(2) as pool:
        start = time.monotonic()
        results = sorted(pool.map(run, [a, b]), key=lambda r: r[0]["finish_s"])
    rows = [r for r, _ in results]
    assert [r["waited_for_producer"] for r in rows] == [False, True]
    assert (
        rows[0]["worker"] == rows[1]["worker"] and rows[1]["reason"] == "exact snapshot"
    )
    assert rows[1]["start_s"] < rows[0]["finish_s"]
    assert rows[0]["test_event_sha256"] == rows[1]["test_event_sha256"]
    assert validate_raw(scratch, item, rows[0], plan) == validate_raw(
        scratch, item, rows[1], plan
    )
    before, after = (files for _, files in results)
    previous, baseline = prior[str(rows[0]["worker"])]
    features = {name + s for _, name, *_ in CASES for s in (".o", "Tests.o")}
    for case, files in [(previous, baseline), (i, before)]:
        expected = {items["c", case]["feature"] + s for s in (".o", "Tests.o")}
        assert {Path(k).name for k in files} & features == expected
    assert before.keys() == after.keys()
    records = [
        {
            "object": name,
            "project": "Codevisor" if name.startswith(LOCAL + "/") else "external",
            "prior_identity_size_mtime": name in baseline
            and old[:4] == baseline[name][:4],
            "prior_sha256": baseline[name][5] if name in baseline else "",
            "same_identity_size_mtime": old[:4] == after[name][:4],
            "same_ctime": old[4] == after[name][4],
            "bytes": old[2],
            "first_sha256": old[5],
            "second_sha256": after[name][5],
        }
        for name, old in before.items()
    ]
    output.mkdir(parents=True, exist_ok=False)
    write_csv(output / "attempts.csv", rows)
    write_csv(output / "objects.csv", records)
    stats = {
        "parent": parent,
        "mode": mode,
        "agent": i,
        "phase": "c",
        "prior_agent": previous,
        "prior_objects": len(baseline),
        "reused_from_prior": sum(
            r["prior_identity_size_mtime"] and r["prior_sha256"] == r["first_sha256"]
            for r in records
        ),
        "matching_content": sum(
            r["first_sha256"] == r["second_sha256"] for r in records
        ),
        "matching_identity": sum(r["same_identity_size_mtime"] for r in records),
        "ctime_changes": sum(not r["same_ctime"] for r in records),
        "listed_objects": len(records),
        "local_objects": sum(r["project"] == "Codevisor" for r in records),
        "bytes": sum(r["bytes"] for r in records),
        "tool_sha256": info["tool_sha256"],
        "objects_file_sha256": digest(output / "objects.csv"),
    }
    (output / "summary.json").write_text(json.dumps(stats, indent=2) + "\n")
    print(json.dumps(stats, indent=2))
    assert stats["matching_content"] == stats["matching_identity"] == len(records)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", type=Path)
    parser.add_argument("parent")
    parser.add_argument("tag")
    parser.add_argument("destination", type=Path)
    parser.add_argument("--agent", type=int, choices=range(1, 21), default=20)
    parser.add_argument("--twin", type=int, default=21)
    args = parser.parse_args()
    probe(
        args.lab.resolve(),
        args.parent,
        args.tag,
        args.destination,
        args.agent,
        args.twin,
    )
