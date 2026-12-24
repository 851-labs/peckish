#!/usr/bin/env python3
"""Sample macOS process counts for a benchmark's descendants without reading their arguments."""

import csv
import json
import os
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path


def snapshot(parent, *, background=False):
    data = subprocess.check_output(
        ["ps", "-A", "-c", "-o", "pid=,ppid=,rss=,%cpu=,comm="],
        text=True,
        errors="replace",
    )
    nodes = {}
    children = defaultdict(list)
    for line in data.splitlines():
        fields = line.split(None, 4)
        if len(fields) != 5:
            continue
        pid, ppid, rss, cpu, name = fields
        try:
            usage = float(cpu.replace(",", "."))
        except ValueError:
            usage = 0
        nodes[int(pid)] = (name, int(rss), usage)
        children[int(ppid)].append(int(pid))
    if parent not in nodes:
        return None
    pending = children[parent][:]
    seen = set()
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        pending.extend(children[pid])
    names = [nodes[n][0] for n in seen]
    result = dict(
        processes=len(seen),
        swift_frontends=names.count("swift-frontend"),
        compiler_drivers=sum(
            names.count(k)
            for k in ["swift", "swift-driver", "swiftc", "swift-test", "swift-build"]
        ),
        test_helpers=names.count("swiftpm-testing-helper"),
        total_rss_mib=round(sum(nodes[n][1] for n in seen) / 1024, 1),
    )
    if background:
        # Coarse context only. Keep aggregate numbers, never names, paths,
        # process arguments or identities of other applications.
        outside = [v for pid, v in nodes.items() if pid not in seen and pid != parent]
        result["outside_cores_est"] = round(sum(v[2] for v in outside) / 100, 2)
        result["other_compilers"] = sum(
            v[0] in ("swift-frontend", "clang", "rustc") for v in outside
        )
    return result


def sample(parent, folder, every=3):
    info = folder / "settings.json"
    while not info.exists():
        try:
            os.kill(parent, 0)
        except ProcessLookupError:
            return
        time.sleep(0.25)
    initial = json.loads(info.read_text())["start"]
    out = folder / "sampling.csv"
    with out.open("x", newline="") as f:
        writer = None
        while not (folder / "summary.json").exists():
            current = snapshot(parent)
            if current is None:
                break
            row = dict(
                seconds=round(time.time() - initial, 2),
                **current,
                free_disk_gib=round(shutil.disk_usage(folder).free / (1024**3), 2),
            )
            if writer is None:
                writer = csv.DictWriter(f, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
            f.flush()
            time.sleep(every)


if __name__ == "__main__":
    sample(int(sys.argv[1]), Path(sys.argv[2]))
