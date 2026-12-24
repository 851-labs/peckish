#!/usr/bin/env python3
"""Test automatic local routing with alternating matched warm edits, alone and in a pair."""

import argparse
import concurrent.futures as cf
import json
import os
import time
from pathlib import Path

from codevisor_bench import MARKER, TOOL, cmd, digest, verify, write_csv
from codevisor_changes import REVISION
from round_bench import clear_receipts, power, state_exists, versions
from round_run import attempt, print_result
from round_workload import get


def run(lab, roots, tag):
    assert (lab / MARKER).read_text().strip() == REVISION
    items = get(lab)
    target = lab / "round-runs" / tag
    target.mkdir(parents=True)
    sha = digest(TOOL)
    (target / "settings.json").write_text(
        json.dumps(
            {
                "revision": REVISION,
                "tool_sha256": sha,
                "versions": versions(),
                "jobs": os.environ.get("PECKISH_JOBS", "auto"),
                "power": power(),
                "start": time.time(),
            },
            indent=2,
        )
    )
    rows = []
    for i, p in roots.items():
        assert p.is_relative_to(lab) and p.is_dir() and (p / ".git").is_file()
        assert (
            Path(
                cmd(p, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")
            ).resolve()
            == lab / "cv/.git"
        )
        assert {
            s[3:]
            for s in cmd(
                p, "git", "status", "--porcelain", "--untracked-files=all"
            ).splitlines()
        } == {items["b", i][k] for k in ["production", "test"]}

    def wave(name, ids, phase, mode):
        assert digest(TOOL) == sha
        for i in ids:
            p = roots[i]
            item = items[phase, i]
            for kind in ["production", "test"]:
                path = p / item[kind]
                assert path.is_file() and path.resolve() == path
                src = lab / "edits" / phase / f"{i:02}" / path.name
                if src.read_bytes() != path.read_bytes():
                    path.write_bytes(src.read_bytes())
            verify(p, item)
            clear_receipts(p)
            if name != "prime":
                assert state_exists(p)

        def one(i):
            result = []
            plan = json.loads((lab / "plans" / f"{i:02}.json").read_text())
            for n in [1, 2]:
                row = attempt(
                    roots[i],
                    target,
                    mode,
                    items[phase, i],
                    plan,
                    f"{name}-{mode}-{phase}-{i}-try{n}",
                    start,
                    n,
                )
                row["wave"] = name
                result.append(row)
                print_result(row)
                if not row["problems"]:
                    break
                if not row["status"] or not row["native_build_ok"]:
                    break
                verify(roots[i], items[phase, i])
                clear_receipts(roots[i])
            return result

        with cf.ThreadPoolExecutor(2) as pool:
            start = time.monotonic()
            batches = list(pool.map(one, ids))
        rows.extend(r for batch in batches for r in batch)
        write_csv(target / "attempts.csv", rows)
        assert not any(batch[-1]["problems"] for batch in batches)
        for i in ids:
            verify(roots[i], items[phase, i])

    wave("prime", [1, 2], "b", "native")
    # Every measured B, C and D has the same predecessor under both modes.
    for label, ids in [("solo", [2]), ("pair", [1, 2])]:
        order = ["native", "local", "local", "local", "native", "native"]
        if label == "pair":
            order = ["local" if mode == "native" else "native" for mode in order]
        for n, (phase, mode) in enumerate(zip("cdbcdb", order, strict=True)):
            wave(label + str(n), ids, phase, mode)
        successes = [
            r for r in rows if r["wave"].startswith(label) and not r["problems"]
        ]
        for i in ids:
            for phase in "bcd":
                match = [
                    r for r in successes if r["agent"] == i and r["round"] == phase
                ]
                assert len(match) == 2 and {r["mode"] for r in match} == {
                    "local",
                    "native",
                }
                assert len({r["test_event_sha256"] for r in match}) == 1
    (target / "complete.json").write_text(
        json.dumps({"end": time.time(), "power": power()})
    )


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("lab", type=Path)
    args.add_argument("--first", default="wt/w01")
    args.add_argument("--second", default="wt/w02")
    args.add_argument("--tag", default="local")
    options = args.parse_args()
    lab = options.lab.resolve()
    run(
        lab,
        {1: (lab / options.first).resolve(), 2: (lab / options.second).resolve()},
        options.tag,
    )
