# Peckish, from edit to test result

**A new worktree can borrow a build. An active worktree should be able to keep using the one it already has.** Peckish does the first well. The second still takes a trip through a managed copy of the source when you run Codevisor’s Swift checks.

> This guide describes the [earlier implementation](https://github.com/851-labs/peckish/tree/c2a942c). See [current behavior](../../REUSE.md) for the changes made since then.

## Follow a Codevisor edit

Suppose an agent edits `StreamMarkdown` and its test in a new Git worktree.

1. **Find what changed.** From Codevisor’s root, `peckish plan --base origin/main` compares against the common ancestor, including committed changes since that point, staged and unstaged edits, untracked nonignored files and deletions. The default base is `HEAD`. The plan describes declared Swift dependencies. Add `--json` to inspect the exact files, targets, tests and reason for choosing them.
2. **Reserve a worker.** When the agent runs `peckish codevisor`, Peckish first captures the submitted changes and obtains a worker. It prefers the last worker that built this worktree when available, then a warm worker, then an empty one. The machine scheduler shares a CPU budget across participating processes under the same macOS login. On the measured Mac, two workers requested seven jobs each. Running tests, unrelated apps and nested tools can still create more threads.
3. **Decide what to run.** Peckish consults Codevisor’s own dry run for Swift checks and hardware requirements. It retains the native formatting and lint checks unless you pass `--tests-only`. After the style checks, Peckish reads the SwiftPM graph when a Swift run is required. For the measured edit, the graph identified four test bundles out of 22. They were `StreamMarkdownTests`, `CodevisorUITests`, `SimulatorPaneTests` and `TranscriptSurfaceTests`. [See the other 19 changes](../../Results/coverage.csv).
4. **Prepare the inputs.** Each Codevisor worker owns a private checkout and Swift build directory at stable paths. Peckish inventories Git-visible inputs, handles Codevisor’s internal links and compares the worker’s files. It removes previous edits, updates changed files and leaves unchanged timestamps and build products in place. Only one command writes to a worker at a time. The agent’s own `packages/swift/.build` stays separate.
5. **Compile and run.** For a narrow selection, the worker trims its private manifest and asks SwiftPM to validate the selected targets. It keeps the full package for ambiguous changes, manifest edits, unsupported plugins, missing declared coverage or hardware checks. Codevisor’s original Swift runner prepares dependencies, reuses its native Rust framework when available, builds and links with SwiftPM, runs test bundles and applies its serial test rules. [Swift’s driver](https://github.com/swiftlang/swift/blob/main/docs/Driver.md#incremental-builds) determines which files need recompilation.
6. **Decide whether to keep the result.** Worker failures propagate. An unsuccessful Codevisor run cannot seed the next one. After a successful run Peckish checks the source again and rejects a superseded result. It records the worker’s build context and the worktree it served. It does not publish a partial pass to Codevisor’s full-check record.

Use `peckish codevisor --full` to request all 22 bundles, including when Codevisor’s planner would otherwise skip the Swift step. The measured full comparison followed Codevisor’s normal hardware-test exclusions for those edits. Narrowing the graph provides earlier feedback and can miss dependencies that exist only at runtime.

## What the other commands do

| Command or feature | Behavior in the measured version |
|---|---|
| `peckish build` | Runs the installed SwiftPM toolchain. Supports `--target`, `--product` or `--build-tests`, Debug and Release, and verbose output. A successful build publishes products for that worktree. |
| `peckish products` | Prints the last successfully published product directory for the worktree and configuration. A failed build leaves the previous export intact. Check the exit status before launching it. |
| `peckish test` | Builds and executes real tests in a self-contained Swift package. Supports an explicit filter, skips, XCTest and Swift Testing options. `--affected` opts in to graph selection. The Codevisor command defaults to affected checks. |
| `peckish warm` | Explicitly prepares test builds for the generic SwiftPM workers in sequence. For Xcode it runs a build for testing. This costs CPU and requires an explicit request. The 20-worktree Codevisor experiment used no speculative warm-up. |
| `peckish pool` and `peckish machine` | Show repository workers and their stored state, or active machine reservations and waiters. A request still waiting for a worker is outside the CPU queue. |
| `--project` or `--workspace` with `--scheme` | Uses Xcode on the host Mac with separate DerivedData per worktree, configuration and scheme. Requests shared compiler caching with path mapping. Supports `--only-testing` and checks the Xcode result bundle. Automatic SwiftPM test selection is separate. |
| `peckish serve --target Name`, `check`, `status` and `stop` | Optional SourceKit service for feedback while editing. A clean reference worktree prepares a target once. The service checks edits in memory and can inspect likely callers. Broad changes require a real build. It produces no executable or passing test result. [Diagnostic limits](../../DIAGNOSTICS.md) |

### What actually gets shared

- **Generic SwiftPM** saves separate build states per worktree on its assigned worker. A new worktree can start with a matching or similar successful state via an APFS copy-on-write clone when supported. A returning worktree can resume its saved state. The tested SwiftPM version lacked the optional shared compiler cache flags.
- **Codevisor** keeps one rolling build per worker. With two workers there are two current builds. A third worktree may replace the first worktree’s edits. Returning to the previous worker helps when it still holds the relevant build. Neither second-edit client switched workers in the measured run.
- **Xcode** uses its own compiler cache and builds in the original checkout. Its per-worktree build database stays private.
- **Results** remain separate from compiled outputs. Peckish has no general task-result cache, remote build farm or automatic background prediction. Codevisor can skip work on a native pass it already knows about. Peckish’s worker tests do not add that record to the original worktree.

The [configuration guide](../../README.md#configuration) explains the CPU budget, workers, requested parallelism, state retention and cache locations. These are cooperating processes on one trusted Mac. This setup provides no security boundary between agents.

## Why the second edit regressed

Both stock worktrees had working local builds. Both Peckish workers had working private builds. Each edit changed one implementation and one test. The runners exercised the same 22 bundles in each worktree. Each full run reported 5,336 passes and 13 skips per worktree. The two jobs ran concurrently, so the later finish determined the overall wait.

| Second edit | Stock total | Peckish full total | Difference in SwiftPM build time | Difference outside SwiftPM | Net wait |
|---|---:|---:|---:|---:|---:|
| CodevisorCore | 39.68s | 48.06s | −1.94s | +10.31s | +8.37s |
| StreamMarkdown | 23.96s | 36.80s | −0.67s | +13.51s | +12.84s |

In the slower-to-finish `CodevisorCore` worktree, stock launched style checks alongside the Swift runner. The formatter and linter took 7.0s together and overlapped the Swift work. Peckish spent 5.962s on its initial checks, scheduling and style, then 3.792s on setup before starting that runner. The two CPU reservations waited just 1ms in total. The runner and final validation took 38.287s. The enclosing process added about 15ms.

The end-to-end timing includes test execution and any variation in those tests. The “outside SwiftPM” column subtracts the SwiftPM build timer from elapsed time on each side. It includes ordinary runner work. The measurements do not isolate the independent effect of overlapping style or removing a scan.

Full checks consumed 188.24 CPU seconds across the pair compared with 177.62 for stock, a 6.0% increase. The affected run used 113.86 CPU seconds and finished in 40.54s with 10 of 44 bundle executions. That saved 35.9% of CPU with narrower coverage and took 0.85s longer than stock. This was one pair of scripted follow-up edits. It cannot establish the expected slowdown for every warm worktree.

[Phase timings](warm-edits.csv) · [Original test counts and source hashes](../../Results/repeat.csv) · [Codevisor’s parallel local checks](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/scripts/check.mjs#L218-L232) · [Peckish’s ordering](https://github.com/851-labs/peckish/blob/c2a942c/Sources/CodevisorBuild.swift)

### A separate measurement of input processing

I ran the released input routines on two disposable worktrees at [the same Codevisor revision](https://github.com/851-labs/codevisor/tree/aa674c0c1901a8006066dfe9f4a6510a1f476507). The generated sources matched the original experiment by content hash. After the initial copies, I changed the implementation and assertion back and forth, interspersing identical requests. Both worktrees ran concurrently. The sample size counts individual worktree requests.

| Median per request | Two files to update, 10 observations | Already synchronized, 6 observations |
|---|---:|---:|
| Two source inventories and worker comparison | 2.36s | 2.29s |
| All measured routines including those inventories | 3.02s | 2.93s |
| CPU for those routines | 3.35s | 3.23s |

[BuildInputs](https://github.com/851-labs/peckish/blob/c2a942c/Sources/BuildInputs.swift) inventoried 11,948 entries per source snapshot, hashed regular files, walked the worker copy and rechecked the caller after the simulated work. The difference between touching zero and two files was small. The probe also measured three Git change checks, a full-plan graph read and toolchain lookup. It excluded the Node planner, format, lint, actual Swift build and test runner, worker locks and additional submission checks. The “already synchronized” case directly called these routines on identical files. A planner skip can bypass the routines entirely. The figures are a separate diagnostic and must not be added to the end-to-end times. [Per-request probe data](input-probe.csv)

## How I would make Peckish a progressive enhancement

**Choose the cheapest place to finish the requested checks before reserving a build worker.** Keep the requested coverage and the machine budget independent of that choice.

1. Ask the native planner first. Honor safe existing skips. Separate a request for full coverage from a request to force fresh execution. Neither a narrow pass nor a stale input may count as a full pass.
2. If the compatible build is local, run the native checks there with their usual overlap under the machine budget. If the compatible build is on a worker, keep it there. Switching blindly can trigger another cold build.
3. On a returning worker, track changed and deleted inputs since that worker’s last successful state. Reuse a validated graph when its inputs are unchanged. Fall back to a full comparison if tracking is interrupted, links change or the toolchain or manifest is uncertain. Preserve the final stale-input check.
4. For a fresh worktree, use a compatible worker when the saved compilation justifies setup. Share deterministic, expensive dependency outputs using verified inputs and toolchain settings. Let concurrent identical requests wait for one producer. Keep mutable compiler databases private and run environment-sensitive tests live.
5. Measure fresh batches and repeated edits separately. Keep full coverage identical on both sides. Report latency including queue time, CPU, files examined, files copied and the reason for choosing the build location. Test solo warm edits, two warm clients and a mixed fleet before changing defaults.

[Turborepo](https://turborepo.dev/docs/crafting-your-repository/caching) fingerprints tasks and restores declared outputs. Its [task graph](https://turborepo.dev/docs/crafting-your-repository/configuring-tasks) also allows independent work to overlap. In the [earlier Codevisor history replay](../Codevisor-study/README.md#how-much-would-task-caching-add), a conservative key for the whole Swift step had zero repeats among 240 Swift requests. This was a model of distinct changes. It suggests more value in reusing the unchanged dependencies inside a changed build than in caching one pass for the entire command.
