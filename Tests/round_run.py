"""Per-attempt metering and proof for one revision of one Codevisor worktree."""

import json
import os
import re
import shutil
import subprocess
import time

from codevisor_bench import CONTROL, TOOL, digest, match, parse
from verify_codevisor import ALL, BUNDLES, count, events, fingerprint

MINIMUM_FREE_GIB = 12

COMMANDS = {
    "native": CONTROL,
    "full": [str(TOOL), "codevisor", "--base", "HEAD", "--full"],
    "affected": [str(TOOL), "codevisor", "--base", "HEAD"],
    "local": [str(TOOL), "codevisor", "--base", "HEAD", "--full"],
}


def env_for(folder):
    return dict(
        os.environ,
        PECKISH_HOME=str(folder / "pool"),
        PECKISH_WORKERS="2",
        PECKISH_BUDGET="14",
        PECKISH_JOBS="7",
        PECKISH_KEEP="16",
        PECKISH_MIN_FREE_GIB=str(MINIMUM_FREE_GIB),
        PECKISH_LOCATION="auto",
    )


def attempt(p, folder, mode, item, plan, label, started, attempt_no=1):
    stdout = folder / (label + ".log")
    cmd = ["/usr/bin/time", "-lp", *COMMANDS[mode]]
    env = env_for(folder)
    if mode == "local" and "PECKISH_JOBS" not in os.environ:
        env.pop("PECKISH_JOBS")
    begin = time.monotonic()
    with stdout.open("xb") as f:
        result = subprocess.run(
            cmd, cwd=p, env=env, stdout=f, stderr=subprocess.STDOUT, check=False
        )
    stop = time.monotonic()
    output = stdout.read_text(errors="replace")
    direct = mode == "local" and "Location · local · native full check" in output
    stream_path = stdout
    if mode == "native" or direct:
        stream_path = folder / (label + ".swift.log")
        actual = p / "tmp/build/check/swift_test.log"
        if actual.exists():
            shutil.copy2(actual, stream_path)
        else:
            stream_path.touch()
    stream = stream_path.read_text(errors="replace")
    row = parse(
        item, plan, "native" if direct else mode, output, stream, result.returncode
    )
    row.update(
        mode=mode,
        round=item["round"],
        label=label,
        attempt=attempt_no,
        start_s=round(begin - started, 5),
        finish_s=round(stop - started, 5),
        elapsed_s=round(stop - begin, 5),
        queue_and_run_s=round(stop - started, 5),
        source_sha256=item["source_sha256"],
        test_sha256=item["test_sha256"],
        tool_sha256=digest(TOOL) if mode != "native" else "",
        log_sha256=digest(stdout),
        test_log_sha256=digest(stream_path),
    )
    native = mode == "native"
    row["location"] = (
        "native" if native else match(r"\[peckish\] Location · (\w+)", output, "")
    )
    row["reason"] = (
        "independent worktree"
        if native
        else match(r"\[peckish\] Location · \w+ · ([^\n·]+)", output, "").strip()
    )
    row["worker_ms"] = match(r"Codevisor done · worker (\d+) ms", output)
    row["admission_ms"] = match(r"admitted (\d+) ms", output)
    row["plan_ms"] = match(r"Plan · (\d+) ms", output)
    row["entries"] = match(r"Plan · \d+ ms · (\d+) entries", output)
    row["reads"] = match(r"entries · (\d+) content reads", output)
    row["worker_reads"] = match(r"source reads · (\d+) worker reads", output)
    row["files_installed"] = match(r"(\d+) files updated · setup", output)
    row["graph_hits"] = output.count("[peckish] Graph · hit ·")
    row["graph_evaluations"] = output.count("[peckish] Graph · evaluated ·")
    row["compiler_policy"] = match(r"\[peckish\] Compiler · ([^\n]+)", output, "")
    row["waited_for_producer"] = "Joined identical" in output
    row["format_s"] = match(r"✓ swift:format:check ([0-9.]+)s", output)
    row["lint_s"] = match(r"✓ swift:lint ([0-9.]+)s", output)
    row["style_swift_overlap_ms"] = ""
    tasks = {
        name: (int(a), int(b))
        for name, a, b in re.findall(
            r"\[peckish\] Task · (\w+) · start (\d+) ms · end (\d+) ms", output
        )
    }
    for name in ["style", "prepare", "swift", "verify", "publish"]:
        row[name + "_ms"] = "" if name not in tasks else tasks[name][1] - tasks[name][0]
    if "style" in tasks and "swift" in tasks:
        a, b = tasks["style"]
        c, d = tasks["swift"]
        row["style_swift_overlap_ms"] = max(0, min(b, d) - max(a, c))
    row.update(
        passed="",
        skipped="",
        test_event_sha256="",
        actual_bundles="",
        selected_control_sha256="",
    )
    fail = row["problems"].split(",") if row["problems"] else []
    if row["location"] != (
        "native" if native else "local" if mode == "local" else "shared"
    ):
        fail.append("wrong_location")
    if row["network_hash"] != "a3e05aa4b32d4061":
        fail.append("unexpected_net_key")
    if result.returncode == 0:
        try:
            ran = events(stream)
            selected = set(plan["tests"])
            narrow = {k: v for k, v in ran.items() if k[0] in selected}
            expected = selected if mode == "affected" else ALL
            assert set(ran) == {
                (bundle, key) for key, bundle in BUNDLES.items() if bundle in expected
            }
            row["passed"], row["skipped"] = count(ran)
            row["test_event_sha256"] = fingerprint(ran)
            row["selected_control_sha256"] = fingerprint(narrow)
            row["actual_bundles"] = "|".join(sorted({k[0] for k in ran}))
            assert row["passed"] + row["skipped"] == row["tests"]
        except (AssertionError, KeyError, ValueError, StopIteration) as error:
            fail.append("check_events")
            (folder / (label + ".parse-error")).write_text(str(error)[:3000])
    row["problems"] = ",".join(fail)
    (folder / (label + ".json")).write_text(json.dumps(row, indent=2))
    return row


def print_result(row):
    print(
        time.strftime("%H:%M:%S", time.gmtime()),
        row["label"],
        row["location"],
        row["reason"],
        "command",
        row["wall_s"],
        "cpu",
        row["cpu_s"],
        "build",
        row["swiftpm_build_s"],
        "passed",
        row["passed"],
        row["problems"] or "ok",
        flush=True,
    )
