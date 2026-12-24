# Peckish on Codevisor · 20 Swift worktrees

> Historical measurements from an earlier Peckish build. See [the benchmark status](ROUNDS.md) for the newer, partial experiments.

**For the same 440 bundle runs, the shipped Peckish build cut elapsed time from 45m 10s to 24m 10s.** That saved 21m 00s of waiting and 3h 53m 33s of CPU. The full-suite matches include every reported pass and skip in all 20 worktrees.

**With target selection enabled, elapsed time fell to 17m 11s.** It saved another 6m 59s of waiting and 30m 55s of CPU compared with the full run. The 20 clients ran 122 of 440 bundles, so this mode provides narrower coverage. Use `peckish codevisor --full` for all bundles and `peckish codevisor` for feedback while editing. Use `--base origin/main` when that is the branch containing the common base.

| 20 distinct changes | Bundle runs | Last result | Time saved | Total CPU | CPU saved |
|---|---:|---:|---:|---:|---:|
| Stock Codevisor | 440 | 45m 10s | — | 6h 26m 24s | — |
| Peckish full | 440 | 24m 10s | 46.49% | 2h 32m 51s | 60.44% |
| Peckish affected | 122 | 17m 11s | 61.95% | 2h 01m 56s | 68.44% |

Each saving uses stock Codevisor as its baseline. Total CPU is the sum of user and system processor time. All 60 requests in the table passed on their first attempt. The full run matched stock’s **106,720 passes and 260 skips**. The affected run matched **42,609 passes and 16 skips** in the selected bundles. Totals count executions, including tests run separately for each worktree. No test result caching or speculative worker prebuild was used. An [earlier trial](#a-full-run-including-a-retry) had a failure and a successful retry.

## What an agent waited for

| Batch | First | Median | 95th percentile | All 20 |
|---|---:|---:|---:|---:|
| Stock Codevisor | 4m 48s | 25m 24s | 42m 45s | 45m 10s |
| Peckish full | 5m 37s | 14m 54s | 23m 37s | 24m 10s |
| Peckish affected | 2m 32s | 10m 57s | 16m 01s | 17m 11s |

![Successful jobs completed over time for stock, the fresh full repeat and affected selection](Results/timeline.svg)

The first full result took 49 seconds longer with Peckish. Each worker began with an empty build directory. **By minute 15, 5 agents had results on stock Codevisor, 10 with Peckish full and 17 with affected tests.** The median full result arrived 10m 30s sooner. Requests can acquire workers in different orders, so compare the distribution of completion times.

Adding up all 20 clients’ waits, including time in the queue and time running checks, gives 8h 24m 12s on stock, 5h 01m 53s on full and 3h 29m 29s on affected. Those waits overlap. The full run saved 3h 22m 19s of cumulative agent waiting during a batch that finished 21 minutes earlier.

## How much compilation carried over?

Both Peckish modes started two workers cold. The other 18 worktrees each continued a successful build at the same path. **Every one of those 18 full runs used less CPU than stock for the identical edit.** Across those edits the command averaged 379 CPU seconds with Peckish and 1,160 with stock. The overall savings above also charge Peckish for both cold builds.

Median SwiftPM build time across all requests went from 204.3s on stock to 97.7s with full coverage and 56.7s with target selection. The sampled peak of Swift compiler frontend processes went from 28 to 14 on both Peckish runs.

| Successful incremental jobs | Jobs | Local objects unchanged / listed | Dependency objects unchanged / listed |
|---|---:|---:|---:|
| Earlier full with recovery | 17 | 70,630 / 72,454 (97.5%) | 15,878 / 15,878 |
| Full, shipped version | 18 | 75,666 / 76,716 (98.6%) | 16,806 / 16,812 |
| Affected | 18 | 49,145 / 51,033 (96.3%) | Excluded |

Measured CPU seconds divided by elapsed seconds gave an average of 8.6 busy cores on stock, 6.3 for full coverage and 7.1 for affected tests. These averages describe the timed commands. Other processes can also use the Mac’s cores.

The [object audit](Tests/object_evidence.py) read Swift Build’s linker input lists after each successful job. It counted a file as unchanged only when the same relative path, device, inode, size, modification and status-change times matched a previous observation on that worker since its last cold start. Aggregate product objects were excluded. The affected audit counted only the selected local targets because the external dependency set can change between projections. Each observation checked that the new Swift implementation and test objects were present and no other generated feature from the experiment was listed. The earlier full trial has 17 successful incremental jobs because a failed incremental request forced another cold start.

An unchanged object shows that existing output remained available. Modules can still be emitted, dependencies checked, binaries linked and tests run. Use the measured CPU savings to judge the speed benefit. The full runs measure the combined effect of scheduling, stable build paths, dependency reuse and integration overhead. This experiment cannot assign a standalone percentage to each feature.

## Why selection helps some changes more

The `SimulatorPane` change reached one bundle with 33 tests. The `CodevisorProtocol` change reached 13 bundles with 4,162 reported tests. Shared modules can bring a large part of the graph into scope. If graph ownership is unclear, the package manifest changes or the upstream planner requires hardware coverage, Peckish retains the full package. Use the full runner to catch issues outside the declared graph.

## A second edit on warm worktrees

The main experiment represents agents starting new worktrees. Here two clients, `StreamMarkdown` and `CodevisorCore`, first built their own new changes. They then changed both the Swift implementation and expected assertion value again. Only the second request is timed below. Both native build directories already existed. Each Peckish mode already had two active build states. Each runner verified a new result for both inputs.

| Two changed worktrees | Last result | Total CPU | SwiftPM timers, one per worktree | Bundles |
|---|---:|---:|---:|---:|
| Stock Codevisor | 39.7s | 177.6s | 10.8s, 25.5s | 44 |
| Peckish full | 48.1s | 188.2s | 10.2s, 23.6s | 44 |
| Peckish affected | 40.5s | 113.9s | 6.7s, 18.4s | 10 |

In both Peckish runs, each worktree returned to the worker that had built its first change. Each worker updated only the two edited files. Stock finished full checks 8.4 seconds sooner and used 10.6 fewer CPU seconds. Peckish still scanned and synchronized each checkout, ran style first and checked the inputs again after testing. The narrower affected run used 35.9% less CPU than stock while finishing 0.9 seconds later. For a couple of already-built worktrees, I’d keep Codevisor’s existing full command. This two-client check cannot predict the cost of 20 simultaneous edits to warm worktrees.

[Second-edit results](Results/repeat.csv) · [Two-worktree harness](Tests/codevisor_warm.py)

## Scope and repeatability

### A full run including a retry

The first Peckish full batch, before the worker preference change, took **28m 03s and 11,061.58 CPU seconds** for all 20 worktrees, including 21 invocations. The first 20 invocations used 10,491.11 CPU seconds. Client 18 exited 1 on the existing [client-disconnect assertion](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/packages/swift/CodevisorCoreMac/Tests/CodevisorCoreMacTests/ComputerUseReadBudgetTests.swift#L52-L65). Peckish propagated the error. The next request on that worker started cold. I resubmitted the same files under the same budget. That retry used 570.47 CPU seconds, passed the assertion and matched stock’s 5,336 passes and 13 skips for that worktree. The cause of the initial failure remains unresolved.

The retry finished before the final original request. The elapsed time above includes its wait and execution plus the impact of contention on the rest of the queue. Only successful runs count toward the test coverage totals. All attempts count toward CPU time. The helper placed the retry on the original batch clock using the median offset of closed client logs. That estimate affects the median completion time by a fraction of a second. The last completion was measured directly on the main controller’s clock. The retry ran in a separate process tree, so its sampled compiler counts are omitted from the primary concurrency comparison.

[Every attempt, including the failed test](Results/initial/full-attempts.csv) · [Totals with recovery](Results/initial/full-recovery.csv) · [Recovery cost checker](Tests/codevisor_recovery.py)

### How to read these runs

The earlier build used the first free worker. It completed the [affected run](Results/initial/affected-summary.json) in 17m 05s with 7,260.03 CPU seconds. In a [follow-up with two clients](Results/initial/affected-two-edits.csv), the two worktrees swapped workers even though both were free. Each worker installed the other worktree’s changes and a different manifest. Those second edits took 105.4s and 611.46 CPU seconds. The current build prefers a free worker that just built this worktree. If it is busy, another worker may take the job. The original measurements and executable hashes are in [initial results](Results/initial/settings.json).

The main table uses the same stock batch and fresh runs of both modes after that change. The measurements characterize these changes on one Mac. They cannot isolate the effect of routing alone. Changing the worktree order changes which edits a worker has to remove and which dependencies are already available. Test timing varied too. One stock [serial group](Results/agents.csv) took 197.7s. The next job ran alongside it. All timings include those waits.

This workload favors sharing because many worktrees start at one revision with small additive changes. Already-warm private worktrees, extensive API changes, different build configurations or frequent manifest changes can reduce the benefit. Test selection uses declared relationships. A full run still has value for runtime interactions outside that graph.

## What ran

The baseline is [Codevisor’s macOS Swift CI job](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/.github/workflows/ci.yml#L126-L151) at [aa674c0](https://github.com/851-labs/codevisor/tree/aa674c0c1901a8006066dfe9f4a6510a1f476507). The timed command ran in each worktree at the repository root.

```sh
node scripts/check.mjs --base=HEAD --lanes=swift-style,swift
```

It ran Codevisor’s own change planner, Swift formatting, baseline-aware SwiftLint and [Swift runner](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/test-swift.mjs#L34-L73). The runner ensured the Turbo-keyed Rust framework, [prepared Swift package artifacts](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/packages/devtools/src/swift-artifacts.ts#L95-L124), built and linked test bundles with SwiftPM, ran the bundles in parallel, then ran its separate main-serial-executor selection. For these changes [the upstream planner](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/check-plan.mjs#L27-L38) passed `--skip-hardware-codec-tests` in every run. The reported pass and skip counts refer to tests the runner reported. A test filtered out before launch contributes to neither count.

| Command at Codevisor’s root | Checks and compilation |
|---|---|
| `peckish codevisor --full` | Consult the upstream plan. Run the Swift style lane in the caller. Run the original `scripts/test-swift.mjs` on a private copy of the build inputs with `-j 7`, preserving the original package manifest and selected hardware policy. |
| `peckish codevisor` | Follow the same steps. Use SwiftPM’s target graph to keep the changed targets, every reachable test bundle and their dependencies. Restrict the manifest in the worker only. Ask SwiftPM to check the selected targets before building. |

The stock checker can overlap style and test lanes. Peckish runs style before the test runner on each worker. The runner and scripts were unchanged. The integration splits the two lanes and keeps worker test outcomes out of the caller’s pass cache. No passing test result was substituted for execution. These are Swift package checks. The other CI jobs, macOS and iOS application builds, signing and distribution are outside the measurement.

## Workload and accounting

- **20 independent requests.** The harness held 20 real, detached Git worktrees of the same revision. Each got a different small Swift implementation plus a new Swift Testing assertion with a unique printed result. The changes span 13 production modules. These are synthetic edits running in the actual repository. The measurement covers the jobs agents wait for and excludes the agents’ own reasoning time. [Exact edits and source hashes](Results/workload.csv) · [Source generator](Tests/codevisor_changes.py)
- **One machine.** Apple M4 Max, 14 logical CPUs, 36 GiB of memory, macOS 27.2.1, Xcode 27.3, Swift 6.4.4, Node 24.21.0, Bun 1.4.2, Turbo 2.6.1 and Rust 1.98.1. No remote builders. Both sides admitted at most two active jobs. A fresh Swift build occupied roughly 8 GB in the pilot. Twenty simultaneous cold builds would have exceeded the available disk space. Stock used an external two-place queue with its default compiler parallelism. All 20 Peckish clients started together and competed for two managed workers under a shared budget of 14. Each requested seven compiler jobs. The machine budget is cooperative. Other programs and internal parallelism of tools can still consume CPU.
- **Starting state.** The 20-client batches were sequential. Stock ran first, followed by the early full and affected trials, then both modes again with the shipped executable. Each 20-request batch started with empty worktree Swift build directories, fresh Codevisor check state and, for Peckish, an empty pool. The supplemental two-client checks used additional worktrees and retained the corresponding Peckish pool. Each native worktree’s build directory was reclaimed after that job finished. Peckish kept one rolling SwiftPM build directory per worker for the duration of its batch. Worktree creation, tool installation, a frozen Bun install and the initial Rust framework build were outside the timed interval. Turbo reported 9m 37s for that one-time build. All jobs checked and reused the same `a3e05aa4b32d4061` native artifact. Ordinary system, dependency, lint and filesystem caches remained available between runs. Setup pilots preceded the timed batches.
- **Time.** Elapsed time runs from release of the batch through the last command exit. Each agent’s completion time includes the wait since batch release. The median averages completions 10 and 11. The 95th percentile uses completion 19. For stock, worker start is the external launch time. For Peckish it includes initial input checks and worker acquisition. Worker time includes any wait for machine capacity. SwiftPM’s `Build complete!` timer covers the build stage, including link work. Different workers can build at the same time, so only the last finish measures the time to drain the queue.
- **CPU.** Sum of macOS `/usr/bin/time -lp` user and system seconds for each command and its accounted subprocesses. One CPU-hour is one core busy for an hour, or ten cores busy for six minutes. This excludes the external harness, sampling, cleanup and work outside the measured process trees. Dividing CPU seconds by elapsed seconds yields average busy cores, which can rise even when total CPU falls. Process counts are sampled approximately every three seconds. Sampling started about 196 seconds into the stock run. The peaks are observations from the samples. Actual counts can be higher.
- **Correctness.** The harness checked the Git revision, both file hashes and working tree status, formatting and lint results, native artifact reuse, SwiftPM build, test count, exit status and each edit’s unique runtime result. [The evidence checker](Tests/verify_codevisor.py) also compared the full multiset of passed and skipped Swift Testing display names within each bundle and serial invocation. Selected runs were checked against the corresponding subset of each stock run. Repeated names retain their counts. Some printed parameter values contain newlines. The checker recognizes Swift Testing record symbols even when another thread has written part of a line. An empty serial filter is legitimate when all selected tests ran in the parallel phase. The checker still requires every expected group and test result. These comparisons cannot guarantee that a test omitted by dependency analysis would pass on a future change.

## Reproduce the experiment

Use a trusted local clone containing the pinned commit, an Apple silicon Mac, Codevisor’s [toolchain prerequisites](https://github.com/851-labs/codevisor/tree/aa674c0c1901a8006066dfe9f4a6510a1f476507), Python 3.10+ and enough free space for the checkouts and generated products. The following commands run from the extracted Peckish directory. Choose a local APFS volume for the scratch directory. The harness expects the pinned Node, Bun, Turbo, Swift and Rust tools to be on PATH. Codevisor’s own tooling may fetch and install dependencies.

```sh
./build.sh
export CODEVISOR_REPO=/absolute/path/to/codevisor
scratch="$(mktemp -d "$TMPDIR/peckish-cv.XXXXXXXX")"
export CODEVISOR_NET_ARTIFACTS_ROOT="$scratch/net"
export CODEVISOR_SWIFT_ARTIFACT_STORE="$scratch/artifacts"
export CODEVISOR_SWIFT_PACKAGE_CACHE="$scratch/packages"
export CODEVISOR_COMPILATION_CACHE="$scratch/xcode"
export CODEVISOR_BUN_CACHE="$scratch/bun"
export BUN_INSTALL_CACHE_DIR="$CODEVISOR_BUN_CACHE"
export TURBO_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1
unset TURBO_TOKEN TURBO_TEAM TURBO_REMOTE_ONLY
lab="$scratch/experiment"
python3 -B Tests/codevisor_bench.py prepare "$lab" --repo "$CODEVISOR_REPO"
python3 -B Tests/codevisor_bench.py native "$lab" --sample
python3 -B Tests/codevisor_bench.py full "$lab" --sample
python3 -B Tests/codevisor_bench.py affected "$lab" --sample
python3 -B Tests/summarize_codevisor.py "$lab" "$scratch/results"
```

Preparation builds a disposable clone. It never runs a benchmark inside `CODEVISOR_REPO`. The harness reuses the pinned Bun tool binaries across worktrees. The reported experiment provisioned the clone and tools in stages, with a separate Bun install for the first checkout and shared binaries for the others. The included `prepare` command automates this with a single install. On a space-constrained Mac, move the finished `$lab/pool/full` cache off the work volume before the affected batch. Keep `$lab/batches` and `$lab/plans` for verification. Each batch refuses an existing result directory. Use `--tag` to save a new run and pass the corresponding `--native`, `--full` or `--affected` tag to the summary script. The main summary expects 20 successful first attempts in every group. The reported follow-up batches used tags `full2` and `affected2`. A run from a fresh scratch directory can use the default names shown above.

For a failed Peckish request the original failure stays in the log. To reproduce the separate recovery analysis, use `python3 -B Tests/codevisor_retry.py "$lab" full 18` with the actual failed tag and agent number while the batch is still active. It resubmits one unchanged worktree to the same pool. After both commands finish, run `python3 -B Tests/codevisor_recovery.py "$lab" full "$scratch/recovery"`. The recovery table charges CPU for every attempt. It reports successful coverage separately. This is an explicit experiment step, never an automatic retry of a failed assertion by Peckish.

For the separate two-worktree follow-up, run each command after its corresponding 20-client batch, while its pool and logs still exist. The follow-up checks for at least 27 GiB free before the native mode and 11 GiB before each Peckish mode. The script uses two new worktrees per mode, applies the first two edits and runs each command once to establish local state. It then changes both implementations and assertions again and checks the new results. All three second-edit runs must use identical source hashes before the follow-up table can be published.

```sh
python3 -B Tests/codevisor_warm.py native "$lab"
python3 -B Tests/codevisor_warm.py full "$lab"
python3 -B Tests/codevisor_warm.py affected "$lab"
python3 -B Tests/codevisor_warm.py publish "$lab" --output "$scratch/results"
```

[Batch totals](Results/batches.csv) · [Per-agent timings](Results/agents.csv) · [Test selection, event digests and counts](Results/coverage.csv) · [Commands and versions](Results/settings.json) · [Benchmark harness](Tests/codevisor_bench.py)
