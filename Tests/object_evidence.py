"""Inspect the file identities of the object inputs listed by Swift Build.

This is a separate observation from the elapsed and CPU measurements. It
doesn't use .o files left behind by old targets as evidence of active inputs.
"""

import csv
import hashlib
import json
import os
import shlex
from pathlib import Path

from codevisor_changes import CASES

LOCAL = "CodevisorKit.build"


def objects(root, local_targets=None):
    inter = root / "packages/swift/.build/out/Intermediates.noindex"
    if not inter.is_dir():
        raise ValueError("Swift Build intermediates missing for this toolchain")
    files = {}
    for file in inter.glob("*.build/Debug/*.build/Objects-normal/*/*.LinkFileList"):
        package = file.relative_to(inter).parts[0]
        # External targets can vary with the projection. Restrict the
        # affected-only observation to local, selected targets.
        if local_targets is not None and (package != LOCAL or file.stem not in local_targets):
            continue
        data = file.read_text()
        tokens = shlex.split(data) if any(c in data for c in ('"', "\\", "'")) else data.split()
        prefix = str(file.parent) + "/"
        for token in tokens:
            # Each target's own object files only. Exclude the aggregate
            # product objects passed along to the next target's linker.
            if not token.startswith(prefix) or not token.endswith(".o"):
                continue
            key = token[len(str(inter)) + 1 :]
            st = os.stat(token)
            files[key] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if not files:
        raise ValueError("No linker input lists for this version of Swift Build")
    return files


def record(folder, home, worker, i, selection=None):
    (root,) = home.glob(f"v1/*/worker-{worker}/codevisor/workspace")
    files = objects(root, selection)
    features = {v for _, name, *_ in CASES for v in (name + ".o", name + "Tests.o")}
    seen = {Path(k).name for k in files} & features
    feature = CASES[i - 1][1]
    expected = {feature + ".o", feature + "Tests.o"}
    if seen != expected:
        raise ValueError(f"Unmatched feature object files {seen}, expected {expected}")
    (folder / f"{i:02}-objects.json").write_text(json.dumps(files, sort_keys=True))


def evaluate(folder, rows, output):
    records = []
    seen = {}
    previous = {}
    for row in sorted(rows, key=lambda v: float(v["completion_s"])):
        i = int(row["agent"])
        worker = row["worker"]
        location = folder / "retry" / f"{i:02}" if row.get("resubmitted") else folder
        source = location / f"{i:02}-objects.json"
        if not source.exists():
            continue
        files = json.loads(source.read_text())
        before = seen.setdefault(worker, {})
        if row["origin"] == "cold":
            before.clear()
            previous.pop(worker, None)
        same = {key for key, state in files.items() if before.get(key) == state}
        local = {key for key in files if key.startswith(LOCAL + "/")}
        serial = json.dumps(sorted(same)).encode()
        records.append(
            {
                "mode": row["mode"],
                "agent": i,
                "worker": worker,
                "previous_agent": previous.get(worker, ""),
                "state": row["origin"],
                "listed_local_objects": len(local),
                "unchanged_local_objects": len(local & same),
                "listed_external_objects": len(files) - len(local) if row["mode"] == "full" else "",
                "unchanged_external_objects": len(same - local) if row["mode"] == "full" else "",
                "feature_objects_match": True,
                "unchanged_paths_sha256": hashlib.sha256(serial).hexdigest(),
            }
        )
        before.update(files)
        previous[worker] = i
    if records:
        with output.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(records[0]))
            w.writeheader()
            w.writerows(records)
    return records
