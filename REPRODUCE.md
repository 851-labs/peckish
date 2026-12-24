# Reproduce the Codevisor rounds

For the results and their interpretation, see [the report](ROUNDS.md). The small verification commands below work without a checkout, network access or Xcode. Running the entire experiment consumes substantial disk space and several hours of processor time.

## Verify the published subset

From the repository root, run `python3 -B Tests/check_published.py` with Python 3.10 or newer. This checks the earlier 20-worktree trial and the completed portions of the four-round trials. Raw test logs, absolute paths, machine identifiers, battery history and compiled artifacts are excluded.

The full commands below create a **new study** in a clean disposable lab. Build Peckish with `./build.sh` first. The complete two-layout data set has not been collected for the latest revision. The final commands shown below use the results of your new run, including the hash of your own executable.

## Set up a separate lab

The scripts assume an Apple silicon Mac with a working Xcode, APFS, the [pinned repository’s prerequisites](https://github.com/851-labs/codevisor/tree/aa674c0c1901a8006066dfe9f4a6510a1f476507), and a trusted clone containing that Git revision. The tested runtimes were Apple Swift 6.4.4, Xcode 27.3, Node 24.21.0, Bun 1.4.2, Turbo 2.6.1 and Rust 1.98.1. Install these before starting. Use AC power. Allow ample free space for multiple large debug builds, tool dependencies, files written after APFS clones and disposable checkouts.

The scripts run repository code, including dependency setup. Use a new scratch directory outside other checkouts. Run the examples from the Peckish directory in one shell. Set `CODEVISOR_REPO` to a local trusted clone. The stock, full and selected runs must use the same machine, dependencies, tool paths and executable. Rebuilding Peckish produces a new experiment.

```sh
set -eu
export CODEVISOR_REPO=/absolute/path/to/codevisor
revision=aa674c0c1901a8006066dfe9f4a6510a1f476507
lab=$(mktemp -d)
lab=$(cd "$lab" && pwd -P)
export CODEVISOR_NET_ARTIFACTS_ROOT="$lab/store/net"
export CODEVISOR_SWIFT_ARTIFACT_STORE="$lab/store/artifacts"
export CODEVISOR_SWIFT_PACKAGE_CACHE="$lab/store/cache"
export CODEVISOR_COMPILATION_CACHE="$lab/store/cache-xc"
export CODEVISOR_BUN_CACHE="$lab/store/bun"
export BUN_INSTALL_CACHE_DIR="$CODEVISOR_BUN_CACHE"
export NPM_CONFIG_CACHE="$lab/store/npm"
export TURBO_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1
unset TURBO_TOKEN TURBO_TEAM TURBO_REMOTE_ONLY
unset PECKISH_JOBS PECKISH_LOCATION PECKISH_REHASH PECKISH_NO_GRAPH_CACHE
export PECKISH_HOME="$lab/store/planning"

git init -q "$lab/cv"
git -C "$lab/cv" fetch --depth=1 --no-tags "$CODEVISOR_REPO" "$revision"
git -C "$lab/cv" -c core.hooksPath=/dev/null checkout -q --detach "$revision"
(cd "$lab/cv" && bun install --frozen-lockfile && node scripts/net-artifact.mjs ensure-swift)
python3 -B Tests/round_workload.py "$lab"
```

[round_workload.py](Tests/round_workload.py) creates 20 detached worktrees and 80 pairs of production and test edits. It clones only tracked inputs on APFS. Set `PECKISH_REGULAR_CHECKOUT=1` to use ordinary Git checkouts. Each worktree points its tool binaries at the pinned installation. The harness checks all input hashes and the exact two-file Git status. Keep this lab private and make no other changes inside it. The runner removes its own generated native build directories as each group finishes.

The study started with populated dependency download stores and a prepared native Rust framework. A new machine can incur downloads. Preflight a separate, unmeasured checkout first when comparing to these results. The runners check the exact native artifact key and package layout from this revision. A different SDK, toolchain or cache key can require revisiting those checks.

## Matched rounds

The three commands for one edit are defined in [round_run.py](Tests/round_run.py). Two clients submit together. The next edit starts when both have finished. Ten such pairs cover the 20 worktrees. Each native pair keeps its generated build directories until both clients complete D. Shared runs keep the same worker pool across groups. The runners configure a maximum of 16 retained states per worker and a 12 GiB free-space threshold for the shared trials. Record evictions, since changing the available disk space can change the result.

The local comparison uses the first two worktrees after their native measurements. It reuses the native directories held after D, primes both at B, and leaves the compiler job count unset. The scripts below reproduce the release comparisons. They omit development runs and the pauses between measured intervals.

```sh
bench() {
  caffeinate -s python3 -B Tests/round_bench.py "$lab" "$@"
}
release_trial() {
  python3 -B Tests/round_release.py "$lab" "$@"
}
out="$lab/evidence"
mkdir -p "$out"
bench native pairs-native --layout waves --group 2 --windows 1 --hold-first-pair
caffeinate -s python3 -B Tests/round_local.py "$lab" --tag direct-current
python3 -B Tests/round_evidence.py "$lab" "$out/local-direct" --local direct-current
caffeinate -s python3 -B Tests/round_unchanged.py "$lab" unchanged-current "$out/unchanged"
caffeinate -s python3 -B Tests/round_mixed.py "$lab" mixed-current "$out/mixed"
release_trial mixed-current
release_trial direct-current --local-pair
bench native pairs-native --layout waves --group 2 --resume --windows 3
bench full pairs-full --layout waves --group 2
python3 -B Tests/round_duplicate.py "$lab" pairs-full duplicate "$out/duplicate" --agent 1
python3 -B Tests/round_retry.py "$lab" pairs-full retry "$out/retry"
release_trial pairs-full
bench native pairs-native --layout waves --group 2 --resume --windows 3
bench affected pairs-affected --layout waves --group 2
release_trial pairs-affected
bench native pairs-native --layout waves --group 2 --resume
python3 -B Tests/round_evidence.py "$lab" "$out/waves" pairs-native pairs-full pairs-affected
python3 -B Tests/check_rounds.py "$out/waves" --save
```

The unchanged probe primes Codevisor’s own success receipt and rotates three commands on the same inputs. The mixed probe pairs already-built local checkouts with two new shared checkouts. The duplicate probe creates two more independent worktrees and uses a completed pool. It hashes Swift Build linker inputs, measures two identical concurrent requests and compares the live test results. The retry probe creates a third extra worktree, deliberately fails a runtime assertion, and changes only its runtime environment for the retry. It checks the failed exit, private storage, matching object files and live passing result.

These checks run outside the 20 worktrees’ measured intervals. Keep the parent pool until after the duplicate and retry probes. The release helper deletes that trial’s private compiler state after checking the lab marker, completion, revision, attempt counts and worker markers. It keeps all logs.

`--windows` counts new groups to finish in a process. For battery management, `--pause-below 16` stops at a completed interval boundary when charge is low. Resume only at a complete checkpoint, keeping all original settings and the same executable. Confirm that `complete.json` exists before advancing to another mode. A partial interval requires an audit or a fresh trial. Never discard failed attempts to improve a score.

## Twenty clients at once

The second layout submits all 20 sessions at once. The same client immediately edits and resubmits on completion. Native slots stay with a worktree through its last edit to preserve all warm products in the available disk space. Peckish admits clients through its own shared queue. The main elapsed metric here is the time until all 80 requests finish. Summing client waits would count the same time more than once.

```sh
bench affected stream-affected --layout stream
release_trial stream-affected
bench full stream-full --layout stream
release_trial stream-full
bench native stream-native --layout stream
python3 -B Tests/round_evidence.py "$lab" "$out/stream" stream-native stream-full stream-affected
python3 -B Tests/check_rounds.py "$out/stream" --save
python3 -B Tests/round_timeline.py "$out/stream"
python3 -B Tests/check_study.py "$out" --save --executable ./peckish
```

The experiment uses `/usr/bin/time -lp` around each command. CPU includes measured user and system time. Elapsed intervals use a monotonic clock. [The resource sampler](Tests/sample_builds.py) separately records aggregate process counts, free disk space and estimated background load. It cannot reliably attribute CPU time to individual Swift compiler phases. The build durations come from SwiftPM’s own completion messages.
