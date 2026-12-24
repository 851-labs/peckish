#!/usr/bin/env python3
"""Meter four edits in each of 20 real Codevisor worktrees. Use a disposable lab only."""

import argparse
import concurrent.futures as cf
import csv
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from codevisor_bench import (
    GIB,
    MARKER,
    TOOL,
    clean_build,
    digest,
    plans,
    root_for,
    verify,
    write_csv,
)
from codevisor_changes import REVISION
from round_run import COMMANDS, MINIMUM_FREE_GIB, attempt, print_result
from round_workload import AGENTS, ROUNDS, get, install
from sample_builds import snapshot


def clear_receipts(p):
    # All four edits must actually run the native style and Swift checks.
    # Prior scenario passes are not part of a new scenario.
    state = p / "tmp/build/check/passed.json"
    if state.exists():
        assert state.resolve() == state and state.is_file() and (p / ".git").is_file()
        state.unlink()


def state_exists(p):
    return (
        p / "packages/swift/.build/out/Intermediates.noindex/XCBuildData/build.db"
    ).is_file()


def power():
    out = subprocess.check_output(["pmset", "-g", "batt"], text=True)
    pct = re.search(r"\b(\d+)%", out)
    return ("ac" if "AC Power" in out else "battery", int(pct[1]) if pct else 100)


def safe_to_run(path, need=7):
    if shutil.disk_usage(path).free / GIB < need:
        raise RuntimeError(
            f"Less than {need} GiB available. No new build was launched."
        )


def resources(path, stop):
    start = time.monotonic()
    with (path / "resources.csv").open("x", newline="") as f:
        w = None
        while not stop.is_set():
            stats = snapshot(os.getpid(), background=True)
            if stats is None:
                break
            row = dict(
                seconds=round(time.monotonic() - start, 2),
                **stats,
                free_disk_gib=round(shutil.disk_usage(path).free / GIB, 2),
            )
            if w is None:
                w = csv.DictWriter(f, fieldnames=list(row))
                w.writeheader()
            w.writerow(row)
            f.flush()
            stop.wait(4)


def versions():
    return {
        key: subprocess.check_output(args, text=True, stderr=subprocess.STDOUT).strip()
        for key, args in {
            "os": ["sw_vers"],
            "chip": ["sysctl", "-n", "machdep.cpu.brand_string"],
            "cpus": ["sysctl", "-n", "hw.logicalcpu"],
            "ram": ["sysctl", "-n", "hw.memsize"],
            "swift": ["xcrun", "swift", "--version"],
            "xcode": ["xcodebuild", "-version"],
            "node": ["node", "--version"],
            "bun": ["bun", "--version"],
            "turbo": ["turbo", "--version"],
        }.items()
    }


class Trial:
    def __init__(self, lab, args):
        assert (lab / MARKER).read_text().strip() == REVISION
        assert re.fullmatch("[a-z0-9_-]+", args.tag)
        self.lab = lab
        self.items = get(lab)
        self.roots = {i: root_for(lab, i) for i in AGENTS}
        if not all((lab / "plans" / f"{i:02}.json").is_file() for i in AGENTS):
            plans(lab, [dict(self.items["a", i], agent=i) for i in AGENTS])
        self.plans = {
            i: json.loads((lab / "plans" / f"{i:02}.json").read_text()) for i in AGENTS
        }
        assert sum(len(v["tests"]) for v in self.plans.values()) == 122
        self.mode = args.mode
        self.layout = args.layout
        self.group = args.group
        self.resume = args.resume
        self.windows = args.windows
        self.hold_first_pair = args.hold_first_pair
        self.pause_below = args.pause_below
        if self.pause_below:
            assert self.layout == "waves"
        if args.hold_first_pair:
            assert self.layout == "waves" and self.mode == "native"
            assert self.windows == 1
        self.directory = lab / "round-runs" / args.tag
        self.directory.mkdir(parents=True, exist_ok=args.resume)
        self.tool = digest(TOOL)
        self.rows = []
        self.periods = []
        self.io = threading.Lock()
        self.control = args.mode == "native"
        self.native_builds = self.control or args.mode == "local"
        self.info = {
            "tag": args.tag,
            "mode": self.mode,
            "layout": self.layout,
            "revision": REVISION,
            "source_manifest_sha256": digest(lab / "rounds.csv"),
            "tool_sha256": self.tool,
            "command": ["peckish", *COMMANDS[args.mode][1:]]
            if not self.control
            else COMMANDS["native"],
            "cpus": 14,
            "workers": 2,
            "jobs": "native" if self.control else 7,
            "keep_per_worker": None if self.control else 16,
            "minimum_free_gib": None if self.control else MINIMUM_FREE_GIB,
            "wave_width": self.group if self.layout == "waves" else 20,
            "versions": versions(),
            "start": time.time(),
            "power_start": power(),
            "agent_count": len(AGENTS),
            "rounds": "a" if self.layout == "cold" else "".join(ROUNDS),
        }
        if args.resume:
            assert (
                self.layout == "waves"
                and not (self.directory / "complete.json").exists()
            )
            before = json.loads((self.directory / "settings.json").read_text())
            assert all(
                before[k] == v
                for k, v in self.info.items()
                if k not in ("start", "power_start")
            )
            self.info = before
            self.periods = json.loads((self.directory / "checkpoint.json").read_text())[
                "periods"
            ]
            self.rows = json.loads((self.directory / "checkpoint.json").read_text())[
                "rows"
            ]
            if self.hold_first_pair:
                assert len(self.periods) < len(ROUNDS)
            on_disk = {p.stem for p in self.directory.glob("*-try*.json")}
            assert on_disk == {r["label"] for r in self.rows}, (
                "Incomplete stage needs a separate audit."
            )
        else:
            (self.directory / "settings.json").write_text(
                json.dumps(self.info, indent=2)
            )

    def check_source(self, i, phase):
        item = self.items[phase, i]
        p = self.roots[i]
        for k, h in [("production", "source_sha256"), ("test", "test_sha256")]:
            assert digest(p / item[k]) == item[h], (i, k)
        if phase == "a":
            assert not (p / "packages/swift/.build").exists(), (
                i,
                "nonempty caller scratch at cold launch",
            )
        elif self.native_builds:
            assert state_exists(p), (i, "missing incremental state")
        else:
            assert not (p / "packages/swift/.build").exists(), (
                i,
                "unexpected local build",
            )

    def execute(self, i, phase, window, origin, submitted):
        p = self.roots[i]
        item = self.items[phase, i]
        self.check_source(i, phase)
        assert self.tool == digest(TOOL)
        plan = self.plans[i]
        for attempt_no in [1, 2, 3]:
            safe_to_run(self.lab)
            label = f"{window:02}-{phase}-{i:02}-try{attempt_no}"
            row = attempt(
                p, self.directory, self.mode, item, plan, label, origin, attempt_no
            )
            row.update(
                window=window,
                submit_s=round(submitted - origin, 5),
                layout=self.layout,
                queue_and_run_s=round(row["finish_s"] - (submitted - origin), 5),
            )
            with self.io:
                self.rows.append(row)
                print_result(row)
                temp = self.directory / "attempts.new"
                write_csv(temp, self.rows)
                temp.replace(self.directory / "attempts.csv")
            if not row["problems"]:
                return row
            # Only rerun an actual nonzero test failure on unchanged sources.
            # Observation/parser discrepancies must be audited, not retried.
            if not row["status"] or attempt_no >= 3 or not row["native_build_ok"]:
                raise RuntimeError(label + " " + row["problems"])
            verify(p, item)
            clear_receipts(p)
        raise AssertionError("unreachable")

    def initial(self, agents):
        for i in agents:
            p = self.roots[i]
            assert not (p / "packages/swift/.build").exists(), (
                "Use a fresh worktree build directory"
            )
            clear_receipts(p)
            install(self.lab, self.items["a", i])
        # A cold pair needs two new compiler trees. Once the private workers
        # exist a new wave can resume them without allocating another pair.
        warm = (self.directory / "pool/v1").is_dir() and not self.native_builds
        safe_to_run(self.lab, 7 if warm else 19)
        print("ready", list(agents), self.mode, self.layout, power(), flush=True)

    def close(self, agents, phase):
        for i in agents:
            verify(self.roots[i], self.items[phase, i])
            if self.native_builds:
                assert state_exists(self.roots[i])
                clean_build(self.roots[i])

    def record(self, window, phase, agents, origin, results, before):
        # Controller parsing, cleanup, installing edits and proving inputs
        # after the last result are outside the elapsed interval.
        elapsed = max(row["finish_s"] for row in results)
        measured = [
            row
            for row in self.rows
            if row["window"] == window and (phase == "all" or row["round"] == phase)
        ]
        after = power()
        self.periods.append(
            {
                "mode": self.mode,
                "layout": self.layout,
                "window": window,
                "round": phase,
                "agents": len(agents),
                "attempts": len(measured),
                "elapsed_s": elapsed,
                "cpu_s": round(sum(row["cpu_s"] for row in measured), 2),
                "user_s": round(sum(row["user_s"] for row in measured), 2),
                "sys_s": round(sum(row["sys_s"] for row in measured), 2),
                "start_power": before[0],
                "end_power": after[0],
                "pct_start": before[1],
                "pct_end": after[1],
                "free_gib": round(shutil.disk_usage(self.lab).free / GIB, 2),
            }
        )
        write_csv(self.directory / "periods.csv", self.periods)
        checkpoint = self.directory / "checkpoint.new"
        checkpoint.write_text(json.dumps({"periods": self.periods, "rows": self.rows}))
        checkpoint.replace(self.directory / "checkpoint.json")
        print(
            "completed",
            window,
            phase,
            elapsed,
            self.periods[-1]["cpu_s"],
            after,
            flush=True,
        )

    def burst(self, agents, window, phase):
        if phase != "a":
            for i in agents:
                install(self.lab, self.items[phase, i])
        for i in agents:
            self.check_source(i, phase)
        before = power()
        with cf.ThreadPoolExecutor(2 if self.control else len(agents)) as executor:
            origin = time.monotonic()
            futures = [
                executor.submit(self.execute, i, phase, window, origin, origin)
                for i in agents
            ]
            rows = [f.result() for f in futures]
        self.record(window, phase, agents, origin, rows, before)

    def stream(self):
        self.initial(AGENTS)
        before = power()

        def client(i):
            output = []
            for phase in ROUNDS:
                start = origin
                if phase != "a":
                    install(self.lab, self.items[phase, i], check=False)
                    start = time.monotonic()
                output.append(self.execute(i, phase, 1, origin, start))
            if self.native_builds:
                self.close([i], "d")
            return output

        with cf.ThreadPoolExecutor(2 if self.control else 20) as pool:
            origin = time.monotonic()
            futures = [pool.submit(client, i) for i in AGENTS]
            rows = [r for f in futures for r in f.result()]
        self.record(1, "all", AGENTS, origin, rows, before)
        if not self.native_builds:
            self.close(AGENTS, "d")

    def run(self):
        stopped = threading.Event()
        samples = self.directory / "resources.csv"
        if self.resume and samples.exists():
            samples.rename(self.directory / f"resources-until-{len(self.periods)}.csv")
        sampler = threading.Thread(
            target=resources, args=(self.directory, stopped), daemon=True
        )
        sampler.start()
        try:
            if self.layout == "stream":
                self.stream()
            elif self.layout == "cold" and self.control:
                self.initial(AGENTS)
                before = power()

                def client(i):
                    row = self.execute(i, "a", 1, origin, origin)
                    self.close([i], "a")
                    return row

                with cf.ThreadPoolExecutor(2) as pool:
                    origin = time.monotonic()
                    futures = [pool.submit(client, i) for i in AGENTS]
                    rows = [f.result() for f in futures]
                self.record(1, "a", AGENTS, origin, rows, before)
            else:
                width = self.group if self.layout == "waves" else len(AGENTS)
                finished = 0
                for n in range(0, len(AGENTS), width):
                    agents = list(AGENTS)[n : n + width]
                    phases = ["a"] if self.layout == "cold" else ROUNDS
                    done = [
                        r["round"]
                        for r in self.periods
                        if r["window"] == n // width + 1
                    ]
                    assert done == list(phases[: len(done)])
                    if len(done) == len(phases):
                        continue
                    if not done:
                        self.initial(agents)
                    for phase in phases:
                        if phase in done:
                            continue
                        # Pause only between complete intervals. Do not add a
                        # charging break to the measured turnaround of a batch.
                        if (
                            self.pause_below
                            and self.periods
                            and power()[1] < self.pause_below
                        ):
                            print(
                                "power checkpoint", len(self.rows), power(), flush=True
                            )
                            return
                        self.burst(agents, n // width + 1, phase)
                    if self.hold_first_pair:
                        # Optional follow-up using already-warm products after
                        # the last timed request. No later wave uses this pair.
                        for i in agents[:2]:
                            verify(self.roots[i], self.items[phases[-1], i])
                            assert state_exists(self.roots[i])
                        self.close(agents[2:], phases[-1])
                    else:
                        self.close(agents, phases[-1])
                    finished += 1
                    if (
                        self.windows
                        and finished >= self.windows
                        and n + width < len(AGENTS)
                    ):
                        print("checkpoint", len(self.rows), flush=True)
                        return
        finally:
            stopped.set()
            sampler.join()
        assert self.tool == digest(TOOL)
        summary = {
            "successes": len([r for r in self.rows if not r["problems"]]),
            "attempts": len(self.rows),
            "end": time.time(),
            "power_end": power(),
            "cpu_s": round(sum(r["cpu_s"] for r in self.rows), 2),
            "elapsed_s": round(sum(r["elapsed_s"] for r in self.periods), 5),
        }
        assert summary["successes"] == len(AGENTS) * len(self.info["rounds"])
        (self.directory / "complete.json").write_text(json.dumps(summary, indent=2))
        print(summary, flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("lab", type=Path)
    ap.add_argument("mode", choices=["native", "full", "affected"])
    ap.add_argument("tag")
    ap.add_argument(
        "--layout", choices=["waves", "fleet", "stream", "cold"], default="waves"
    )
    ap.add_argument("--group", type=int, choices=[2, 4, 5], default=4)
    ap.add_argument(
        "--resume", action="store_true", help="Continue a completed wave checkpoint."
    )
    ap.add_argument("--windows", type=int, help="Stop at a safe wave boundary.")
    ap.add_argument(
        "--pause-below",
        type=int,
        default=0,
        help="Stop after a completed wave interval below this battery percentage.",
    )
    ap.add_argument(
        "--hold-first-pair",
        action="store_true",
        help="Preserve two native build directories for round_local after wave one.",
    )
    args = ap.parse_args()
    Trial(args.lab.resolve(), args).run()
