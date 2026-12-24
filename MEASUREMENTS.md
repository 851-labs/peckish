# Earlier measurements on an extracted Swift package

> Historical measurements from an earlier Peckish build. See [the benchmark status](ROUNDS.md) for the newer, partial experiments.

For the full Codevisor workflow, read the [20-worktree comparison](CODEVISOR.md). The numbers below use the earlier generic SwiftPM runner.

**20 fresh SwiftPM worktrees finished in 61.8 seconds with Peckish and 147.3 seconds with ordinary SwiftPM.** The batch needed 77% less reported CPU time. Each worktree built its own changed version, linked a test bundle and ran 248 tests. There was no speculative warm-up.

In the next round, each agent edited its already-built code. Ordinary SwiftPM was faster by 3.5 seconds. The two tools did the same amount of compilation and linking in that round.

## All tests in the extracted package

One measured batch per row, with 20 requests, two concurrent builds and four requested jobs per build. Every row passed 4,960 test executions. Median completion is measured from the start of the batch, including time waiting for a worker. File counts refer to Swift source compilation entries in verbose build logs. Test links count the test bundle link step.

| Work submitted | Tool | Batch | Median completion | CPU seconds | File compilations | Module emissions | Test links |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Fresh worktrees, distinct edits | SwiftPM | 147.27 s | 81.27 s | 846.75 | 3,860 | 100 | 20 |
| Fresh worktrees, distinct edits | Peckish | 61.78 s | 38.89 s | 194.12 | 404 | 28 | 20 |
| Next 20 different edits | SwiftPM | 38.95 s | 22.12 s | 97.26 | 20 | 20 | 20 |
| Next 20 different edits | Peckish | 42.42 s | 23.09 s | 104.23 | 20 | 20 | 20 |
| No changes, tests repeated | SwiftPM | 18.25 s | 9.85 s | 43.11 | 0 | 0 | 0 |
| No changes, tests repeated | Peckish | 19.31 s | 10.69 s | 46.91 | 0 | 0 | 0 |
| One identical new edit | SwiftPM | 37.80 s | 20.66 s | 96.81 | 20 | 20 | 20 |
| One identical new edit | Peckish | 30.64 s | 17.59 s | 67.83 | 2 | 2 | 2 |

**Where the saving came from.** A fresh worktree required 193 Swift file compilations including dependencies and tests. The baseline repeated those 193 compilations 20 times. Peckish did that twice, then needed one file for each of the other 18 requests. That is 404 total, down from 3,860. The median agent finished in 38.9 seconds instead of 81.3. The entire batch finished 2.38× as fast. Every different executable still needed linking.

**What happened when the edits became identical.** The last pair started from 20 different warm worktrees. All 20 then requested the same new source. Peckish compiled the change and linked the bundle twice across the two workers. The test runner still executed 20 times. Individual test results were never reused.

**Where sharing costs time.** After the first round, 20 independent edits required 20 different Swift compilations and links either way. Peckish still inspected inputs and managed build state. Its wall time rose by 8.9% and its reported CPU by 7.2% in that round. On unchanged reruns, the runners accounted for much of the remaining work. A workload dominated by long tests has less to gain from compilation reuse.

## Twenty different files

A separate run added one small function to each of 20 different StreamMarkdown files in the base revision. Each worktree changed just its own function. An additional test checked its own expected value and all 19 unchanged values. This catches accidental carryover from another worktree.

Preparing two worker builds in advance took **27.4 s** and 82.38 reported CPU seconds. After that, the 20 different edits needed **53.2 s** and 122.58 CPU seconds, 20 file compilations and 20 links. All 4,960 tests passed. Charging the full preparation cost brings that to **80.7 s** and 204.96 CPU seconds. This run tested isolation and the effect of prebuilding. It had no separate direct control for this exact workload.

## What was measured

- One Apple silicon Mac, 10 performance cores, four efficiency cores, 36 GiB RAM, macOS 27.2.1, Xcode 27.3, Apple Swift 6.4.4, local APFS storage. Runs are illustrative single observations. System caches were left intact. Each method started its first round with empty project build state. SwiftPM ran first. Peckish used its own empty pool and excluded every caller’s `.build`.
- The harness exported [Codevisor’s StreamMarkdown sources and tests](https://github.com/851-labs/codevisor/tree/aa674c0c1901a8006066dfe9f4a6510a1f476507/packages/swift/StreamMarkdown) at commit `aa674c0c1901a8006066dfe9f4a6510a1f476507` plus MarkdownCore, DefaultBrowser, TestSupport and vendored CMD4C. The reduced SwiftPM manifest builds 117 StreamMarkdown source files plus the support code and tests. It includes 247 existing tests and one added worktree check, across 49 suites. No full Codevisor or Dew app was built in this comparison.
- Each worktree changed [`StreamingWordSegmenter.isASCII`](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/packages/swift/StreamMarkdown/Sources/StreamMarkdown/Views/StreamingWordSegmenter.swift#L45) to return false for one specific ASCII input. A test read the expected input from the agent’s environment at runtime and checked the exceptional and ordinary behavior. Accidentally running a different agent’s binary would fail. Edits were deliberately small and controlled. Public API changes, generics, macros, resources, C++ and many-module changes can invalidate more work.
- The control used `xcrun swift test -j 4 --disable-index-store -v` in each worktree. The other side invoked `peckish test -v`, which used the same SwiftPM settings, with debug configuration explicit. Twenty Peckish clients were submitted together. The direct control queued 20 jobs at the same two-build concurrency. The runner timed from submission to the last client’s exit. Fixture creation and editing are excluded. Queueing, scanning, copying, compiling, linking, running tests and saving state are included.
- Reported CPU sums `user` and `sys` from macOS `/usr/bin/time -lp` across invocations. These totals include accounted children and can exceed elapsed time. They exclude the Python scheduler and can miss separate system services. The counts use the build log’s `Compile … .swift`, `Emitting module for …` and `Link StreamMarkdownTests` lines. They describe compiler work, independent of process count or CPU utilization. Toolchain log formats may change.
- SwiftPM here exposes none of the new [Swift 6.5 build cache flags](https://github.com/swiftlang/swift-evolution/blob/main/proposals/0547-swiftpm-compilation-caching.md). The SwiftPM results came from keeping incremental state at stable worker paths. The optional compiler cache path for newer SwiftPM versions has not been exercised here. Later changes clarified status messages and fixed product export when macOS uses two paths for a temporary folder. The reuse algorithm was unchanged.

## How many workers

An earlier, shorter run selected 14 upstream tests plus the worktree check. Each row below represents 20 fresh builds and 300 test executions. The four-worker run has more CPU expense because four workers need to establish a base build.

| Tool | Workers | Batch | CPU seconds | File compilations | Test links |
| --- | ---: | ---: | ---: | ---: | ---: |
| SwiftPM | 2 | 153.01 s | 880.26 | 3,860 | 20 |
| Peckish | 2 | 55.91 s | 180.38 | 404 | 20 |
| Peckish | 4 | 38.81 s | 277.19 | 788 | 20 |

The four-worker setting is a latency tradeoff. Start with two if CPU contention matters most. This table has no direct four-worker cold SwiftPM control. The shorter runs happened at a different time with different system load. Compare rows within a workload.

## Native macOS Xcode test

The included Ledger fixture has a Swift framework, a second Swift source in that framework and an XCTest bundle. Three worktrees used private DerivedData and a common Xcode compilation cache via `peckish test --project Ledger.xcodeproj --scheme Ledger -v`. Xcode reported 0/72 cacheable tasks reused on the first build, 69/72 after changing a function’s return value in a new checkout and 72/72 in a third checkout matching the first. The changed version produced two replay hits in the test target. The test observed the changed framework at runtime.

Those 72 tasks include SDK work. Xcode’s cache percentage cannot be converted directly to wall time or CPU savings. The check also deliberately supplied a wrong expected value and observed a failing XCTest. An empty selection failed, a framework build exported products and `build-for-testing` through a workspace exported a test bundle.

## The two example apps

**Codevisor** already [maps paths to share Xcode compiler outputs across worktrees](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/.agents/skills/running-dev/SKILL.md#L496-L514). Its developers report macro-related misses and whole-module work on the first edit after a replay. Its [Swift test runner](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/test-swift.mjs#L34-L73) prepares dependencies, separates suites and [launches parallel test bundles](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/test-swift.mjs#L124-L172). The full package also uses links to code outside its directory. The generic SwiftPM snapshotter rejects those links. Use the dedicated `peckish codevisor` command at the repository root for this workflow.

**Dew** has a [repository-specific Makefile](https://github.com/computer-agent-labs/dew/blob/0fff3ca389f9f4031319299a3bd657e498719fef/Makefile) and [generated Xcode project](https://github.com/computer-agent-labs/dew/blob/0fff3ca389f9f4031319299a3bd657e498719fef/project.yml). Keep its bootstrap and engine preparation. A separate earlier experiment on just DewCore and DewCLI found that after a core edit, an aggregate 165/226 Xcode cache hits still left all 30 measured DewCore tasks as misses. Reusing an incremental build in a fixed checkout took 32.78 s compared with 58.39 s for the new checkout with the compiler cache. That was an exploratory build-only comparison outside the Peckish CLI.

## Reproduce

[Batch data](measurements.csv) and [individual worktree data](worktrees.csv) include the full-suite and shorter filtered observations. Each ID joins the two tables. The invocation duration on a direct job starts when its process is launched. Use the completion column to compare user-visible queueing. A separate warm-up row records both base builds executed in sequence.

Use a local trusted Git clone of Codevisor containing the pinned commit. No Codevisor application source is bundled. The script exports selected paths into a temporary project. It leaves the original checkout alone and cleans up the test worktrees. Allow several gigabytes of temporary space. Run from the Peckish directory.

```sh
./build.sh
python3 -B Tests/bench.py /path/to/codevisor --suite all --details --converge
python3 -B Tests/bench.py /path/to/codevisor --engine peckish --case spread --prewarm --phases 1 --details
python3 -B Tests/bench.py /path/to/codevisor --suite filtered --phases 1
python3 -B Tests/bench.py /path/to/codevisor --suite filtered --workers 4 --engine peckish --phases 1
python3 -B Tests/xcode_smoke.py
```

Use `--count 2 --phases 1` for a smaller functional run. Each completed phase prints JSON. The harness checks the expected test count, runner exit and runtime worktree marker for every request. [Return to the usage guide](README.md).
