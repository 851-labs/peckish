#!/usr/bin/env python3
"""Release generated compiler state from a finished round trial in a disposable lab."""

import argparse
import csv
import json
import re
import shutil
from pathlib import Path

from codevisor_bench import MARKER, clean_build, root_for, verify
from codevisor_changes import REVISION
from round_bench import state_exists
from round_workload import get


def release(lab, tag, local_pair):
    if not __debug__:
        raise RuntimeError("Run without -O so verification is active.")
    assert lab.is_dir() and (lab / MARKER).read_text().strip() == REVISION
    assert re.fullmatch("[a-z0-9_-]+", tag)
    run = lab / "round-runs" / tag
    assert run.is_dir() and run.resolve() == run
    info = json.loads((run / "settings.json").read_text())
    assert info["revision"] == REVISION
    assert (run / "complete.json").is_file()
    with (run / "attempts.csv").open() as f:
        rows = list(csv.DictReader(f))
    if local_pair:
        # Only the original pair of generated test worktrees can be released.
        # This never follows a user path, including --first and --second.
        assert "mode" not in info and "jobs" in info
        assert sum(not r["problems"] and r["wave"] != "prime" for r in rows) == 18
        assert {r["mode"] for r in rows} == {"native", "local"}
        items = get(lab)
        pair = [root_for(lab, i) for i in (1, 2)]
        for i, root in enumerate(pair, 1):
            verify(root, items["b", i])
            assert state_exists(root)
        for root in pair:
            clean_build(root)
            print("Released native build from", root.name)
    else:
        assert info["mode"] in ("full", "affected", "mixed") and info["tag"] == tag
        expected = 8 if info["mode"] == "mixed" else 20 * len(info["rounds"])
        assert sum(not row["problems"] for row in rows) == expected
        pool = run / "pool"
        assert pool.resolve() == pool and (pool / "v1").is_dir()
        assert not any(pool.glob("v1/*/worker-*/codevisor/busy"))
        shutil.rmtree(pool)
        print("Released private workers for", tag)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", type=Path)
    parser.add_argument("tag")
    parser.add_argument(
        "--local-pair",
        action="store_true",
        help="Release only wt/w01 and wt/w02 builds after round_local.py.",
    )
    args = parser.parse_args()
    release(args.lab.resolve(), args.tag, args.local_pair)
