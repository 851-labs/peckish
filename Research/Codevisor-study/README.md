# Where Peckish could save work in Codevisor

> Historical feasibility study. See [current behavior](../../REUSE.md) and [measurements](../../ROUNDS.md) for the implementation that followed.

**Choose affected Swift test bundles before building. Share unchanged dependency builds across worktrees.** These address different costs. Replaying successful tests would mainly help retries and agents with identical inputs.

I used [Codevisor at `aa674c0`](https://github.com/851-labs/codevisor/tree/aa674c0c1901a8006066dfe9f4a6510a1f476507). The historical replay, the timed local runs and the CI observations answer different questions. The experiments left Codevisor and Peckish unchanged.

## What the original benchmark measured

The original 20-worktree control used `xcrun swift test -j 4 --disable-index-store -v` in each worktree. Peckish used the same SwiftPM settings with two reusable workers. Both sides admitted two builds at a time. Each worktree had a different implementation edit and ran 247 upstream tests plus a behavior check. I extracted StreamMarkdown, MarkdownCore, DefaultBrowser, CMD4C and test support into a reduced package.

| 20 requests | Direct SwiftPM | Peckish |
|---|---:|---:|
| Fresh worktrees | 147.27 s | 61.78 s |
| Next edit in each warm worktree | 38.95 s | 42.42 s |

These results measure reuse of SwiftPM build state. They exclude Codevisor’s full runner, dependency preparation and app builds. Peckish currently rejects the full package’s links outside its directory. Its current SwiftPM runner executes tests on each request and has a worker limit per repository and package. The new selection and caching ideas below are experiments.

## Where the full project spends time

Codevisor’s [check planner](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/check-plan.mjs#L139-L175) skips the Swift step for unrelated changes. Its [check script](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/check.mjs#L234-L263) remembers passing steps locally using [the command, base revision and changed inputs](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/check.mjs#L132-L151). Running `swift:test` directly bypasses that outer check.

Once selected, the [Swift runner](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/test-swift.mjs#L34-L73) builds the tests, runs bundles concurrently, then handles selected serial suites separately. The [bundle pool](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/test-swift.mjs#L125-L172) allows seven workers per invocation on this 14-core Mac. Twenty independent invocations can each request that capacity. A coordinated budget should cover both compiler work and test workers.

I checked [12 full Swift CI jobs](ci.csv). Ten succeeded. Two reported a failure or incomplete run in CodevisorUITests and are excluded from the medians. The successful jobs had independent medians of **129.65 seconds** for `swift:test`, **90.55 seconds** for SwiftPM’s reported build and **12.75 seconds** from build completion to step completion. The balance includes setup and other overhead. Skipping all post-build work could save at most that final interval if the build stays the same. Local CPU use can differ substantially.

The [pinned CI job](https://github.com/851-labs/codevisor/actions/runs/51258934250/job/158336434838) recorded 122.7 seconds overall and 90.23 seconds building. CI [compares against the last successful build](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/.github/workflows/build.yml#L54-L74). In particular, the [one-file UI test commit](https://github.com/851-labs/codevisor/commit/7a8517c7ae855cae6cf536dfe2f25056696a8506) had a [50-file CI comparison](https://github.com/851-labs/codevisor/actions/runs/51152238838/job/157976082003). Its 91.11-second build covers that wider change set. The CSV preserves both the logged file count and the committed diff count where they differ.

## Local tests with Codevisor’s runner

I retained 21 target definitions from Codevisor and verified them against the full manifest. Eight are test bundles with local dependencies only. These are CodevisorTestSupportTests, CodevisorThemingTests, ACPKitTests, StreamMarkdownTests, CodeHighlighterTests, CodevisorProtocolTests, TranscriptKitTests and AutocompleteTests. The package includes 768 upstream tests plus a runtime check.

| Command or strategy | Tests run | Cold wall | Cold CPU | Swift file compiles | Test links | Warm test edit | Warm source edit |
|---|---:|---:|---:|---:|---:|---:|---:|
| Direct `swift test` | 769 | 33.99 s | 114.90 s | 448 | 8 | 5.79 s | 6.26 s |
| Codevisor `runSwiftTests` | 769 | 30.57 s | 113.06 s | 448 | 8 | 4.76 s | 5.85 s |
| `swift test --filter StreamMarkdownTests` | 248 | 31.32 s | 109.94 s | 448 | 8 | 4.47 s | 5.24 s |
| Build StreamMarkdownTests, then run it | 248 | 15.78 s | 43.57 s | 192 | 1 | 3.35 s | 3.91 s |

For identical test coverage in the last two rows, choosing the target before the cold build used 49.6% less elapsed time and 60.4% less reported CPU. All warm edits compiled one Swift file and linked one bundle. Codevisor’s runner finished the warm source edit slightly sooner than direct SwiftPM and used more CPU time, 9.01 versus 7.49 seconds. That distinction matters when many agents compete for the same cores.

**What ran.** I used `-j 4 --disable-index-store -v` throughout. I invoked Codevisor’s unchanged `runSwiftTests` function with `--skip-hardware-codec-tests`. That includes its bundle execution and serial dispatch. This slice contains no special serial or hardware suites. I excluded the [top-level native and package preparation](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/test-swift.mjs#L229-L244), the other 14 bundles and the app. The targeted experiment manually ran `swift build --target StreamMarkdownTests --disable-xctest` and then Codevisor’s `runBundle` using SwiftPM’s test helper. The benchmark did not time a new graph planner.

**How to interpret the timings.** The [32 local runs](local.csv) used an M4 Max, macOS 27.2.1, Xcode 27.3 and Swift 6.4.4. Each method had its own project. I timed them one at a time. Cold means an empty project build directory with normal system caches, one observation per method. The two warm columns are medians of three edits in varying order. CPU sums user and system time reported by `/usr/bin/time -lp`. File and link counts come from verbose SwiftPM logs.

The first edit series changed a runtime marker in a test. The second installed a behavior check (`prod-seed`, excluded from medians), then changed only [StreamingWordSegmenter.isASCII](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/packages/swift/StreamMarkdown/Sources/StreamMarkdown/Views/StreamingWordSegmenter.swift#L45) on each `prod-edit` run. All checks passed with the expected value. Only one bundle in this slice depends on StreamMarkdown. The full package requires four, so the single-bundle timing is a favorable case.

## How many tests would the dependency graph select?

I replayed [400 first-parent changes](history.csv) from November 16 through December 22, 2026 against the pinned planner. Each diff used its parent as the base and no previous pass. This models independent requests. Real agents can make multiple requests before one commit.

The existing planner skipped Swift for 160 changes. For the other 240, I mapped files to declared targets in the [package manifest](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/packages/swift/Package.swift) and followed dependencies in reverse to find affected test bundles. I kept all 22 bundles for 66 broad or ambiguous changes, including shared tooling, manifest, native inputs and unmapped files. The remaining 174 could be narrowed.

| Across 240 Swift requests | All bundles | Affected bundles | Reduction |
|---|---:|---:|---:|
| Bundle selections | 5,280 | 2,570 | 51.3% |
| Declared `@Test` functions | 1,289,760 | 775,293 | 39.9% |
| Local Swift files in required targets | 923,280 | 750,870 | 18.7% |

The median request selected 8 bundles. The [59-target breakdown](targets.csv) illustrates the range. A change to StreamMarkdownTests selects one bundle. A change to StreamMarkdown itself selects four, including CodevisorUITests, SimulatorPaneTests and TranscriptSurfaceTests. CodevisorClient reaches 11. Always including the three bundles containing serial suites would still reduce selections by 46.7%.

The graph uses `swift package dump-package` at the pinned revision for every diff. I followed links and declared dependencies, respected exclusions and counted 5,374 `@Test` declarations with SwiftSyntax across 1,078 test files. The file measure counts each local Swift file once per request across all required targets. It excludes external packages, native code, generated sources, linking and SDK work. Test functions can be filtered, conditional or parameterized. Neither count predicts elapsed time. Undeclared runtime dependencies and historical graph changes can affect correctness.

## How much would task caching add?

The [input replay](reuse.csv) runs the requests oldest first and assumes successful deterministic tasks with no eviction. It illustrates two ways to avoid much of the same work.

- **One cache entry for the entire Swift step.** Hashing just the Swift package tree gave 41 apparent repeats. Including the eight linked paths reduced that to 29. Adding the runner, native inputs and Xcode version left 19. Including shared tooling left **zero** exact repeats among 240 snapshots.
- **One entry per test bundle.** When requesting all 22 each time, 2,440 of 5,280 requests repeated. Selecting affected bundles first left **zero** repeats among 2,570 requests. An agent retrying unchanged code could still benefit.
- **Reusable build inputs.** Of 10,039 required local target occurrences after selection, 4,042 had repeated inputs. Those targets contained 169,540 of 750,870 local Swift file occurrences. Actual compiler reuse also depends on compiler options, module interfaces, paths and build state.

For each bundle I compared the Git IDs of the target directories and their direct and transitive dependencies, linked content, shared inputs and hardware-test mode. Build inputs omit the test mode. I reset reuse on every broad fallback. This is a conservative cache model with a fixed toolchain. It does not certify that passing results are safe to replay.

### What about 20 simultaneous agents?

I also modeled [12 groups of 20 requests](groups.csv), using the changed targets from consecutive sets of 20 Swift changes as if each group started from a common revision. Every changed target and dependent got its own version. Shared unchanged dependencies counted once per group. Broad fallbacks got a private full build.

For the most recent group, selection reduced 440 bundle requests to 178. Across all 12 groups, local Swift file occurrences went from 923,280 to 750,870 with selection, then to 603,563 with ideal sharing of untouched dependencies. That last step removes another 19.6% of the remaining file count. This model assumes one shared copy and whole-target invalidation. Real incremental builds can reuse individual files, and multiple workers can duplicate common work.

## Suggested implementation order

1. Coordinate build and test concurrency across all worktrees on the machine. Preserve Codevisor’s preparation and serial and hardware test rules.
2. Calculate affected bundles before compilation. Compare the planned subset with full runs before making it the default. Fall back to the full check for uncertain inputs.
3. Share unchanged dependency builds. Measure actual CPU, queue time and agent completion with a mixed 20-worktree workload using the full runner. Keep tests live until repeated, deterministic results justify caching.
