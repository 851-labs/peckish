# Peckish

**Build and test Swift changes across Git worktrees on one Mac.** Peckish gives participating commands a shared CPU budget, uses the Swift package graph to select affected tests, and keeps incremental compiler output available to later worktrees. It runs the installed Swift toolchain. There is no background server to start.

**Start with automatic placement.** A new worktree can borrow a successful build. An already-built checkout can keep using its local Swift products. See [completed measurements and partial experiments](ROUNDS.md) for the evidence behind these choices. The [complete 20-worktree comparison](CODEVISOR.md) used an earlier version.

| Where you are | Fast feedback | Full test coverage |
|---|---|---|
| SwiftPM package root | `peckish test --affected` | `peckish test` |
| Codevisor repository root | `peckish codevisor` | `peckish codevisor --full` |
| Native Xcode project | `peckish test --project App.xcodeproj --scheme App --only-testing AppTests/OneSuite` | Omit `--only-testing` |

Use `peckish plan` to inspect the SwiftPM selection before running it. Add `--base main` when your worktree already has commits. Without it, the comparison starts at `HEAD`. See [how to interpret a run](#reading-a-run) and the [implementation notes](REUSE.md).

## Try it on a Mac

Clone Peckish outside the repository you want to build. Run these commands from the clone with Xcode selected. The executable links the toolchain’s SwiftParser and SwiftSyntax libraries. This source was tested on Apple silicon with Xcode 27.3 and Apple Swift 6.4.4.

```sh
./build.sh
export PATH="$PWD:$PATH"
peckish --help
```

You can use an absolute path to `peckish` in an agent’s instructions. A PATH change in one shell only applies to that shell and its children.

### Swift Package Manager

In each Git worktree, enter the directory containing the same `Package.swift`. Use the same executable and settings for all agents. No changes to the manifest are needed for a self-contained package.

```sh
peckish test
```

| When you want to… | Run |
| --- | --- |
| Build, link and run all tests | `peckish test` |
| Run selected tests | `peckish test --filter MySuite` |
| Build a runnable product | `peckish build --product MyTool` |
| Run the last successful build of that product | `"$(peckish products)/MyTool"` |
| Build a target | `peckish build --target MyLibrary` |
| Compile test bundles without executing them | `peckish build --build-tests` |
| See the cache path and worker status | `peckish pool` |
| Prepare a common base before a burst of new worktrees | `peckish warm` |

Run `peckish warm` **once** from the common base if there is idle capacity. It builds test bundles sequentially on each SwiftPM worker. It costs CPU. Skip it when agents are ready to work now. Each worker can learn from its first real request.

For a build followed by an executable, check the build’s exit code first.

```sh
peckish build --product MyTool && "$(peckish products)/MyTool"
```

### Selecting affected Swift tests

```sh
peckish plan --base main
peckish plan --base main --json
peckish test --affected --base main
peckish test
```

The common ancestor of `main` and the current commit is the comparison point. The planner also sees staged edits, unstaged edits, new nonignored files and deletions. It reads a validated result of `swift package dump-package`, finds the target that owns each changed path and follows reverse dependencies to test targets. It includes their forward dependencies for compilation.

For partial runs the worker appends a target selection to its private manifest. It asks SwiftPM to verify the projected graph before invoking the build. The caller’s manifest stays intact. A manifest change, an unowned file, an unsupported plugin or a target without declared coverage requests the full package. A package with implicit runtime dependencies, local dependencies outside the checkout or a custom runner needs extra validation. Use a complete test run before merging.

### Codevisor

Run these at the **repository root** in a trusted checkout with Codevisor’s native prerequisites installed. Use its normal Node, Bun, Rust and Xcode versions. The [benchmark](ROUNDS.md) identifies the tested commit and the checks exercised.

```sh
peckish plan --base origin/main
peckish codevisor --base origin/main
peckish codevisor --full --base origin/main
peckish codevisor --full --force --base origin/main
peckish machine
peckish pool
```

For an agent that reads every line of console output, keep the command output in a private temporary file and return the real exit status. A direct local check also writes Codevisor’s usual test stream to `tmp/build/check/swift_test.log` when Swift runs. This example assumes `origin/main` is the intended comparison branch. Change it to match your branch policy.

```sh
check_codevisor_changes() {
  local logfile result
  logfile="$(mktemp "${TMPDIR:-/tmp}/peckish-check.XXXXXXXX")" || return 1
  if peckish codevisor --base origin/main "$@" >"$logfile" 2>&1; then
    result=0
  else
    result=$?
  fi
  grep -E '^\[peckish\]|^Build complete!|recorded an issue at|^error:' "$logfile" | tail -20 || true
  printf 'Full log %s\n' "$logfile"
  return "$result"
}

check_codevisor_changes
# On the integration branch or before merging, run check_codevisor_changes --full --force
```

- **Scope.** Peckish asks Codevisor’s change planner before reserving a worker. It honors Codevisor’s “unchanged” and “passed on these inputs before” decisions. A skip is printed as a skip. `--full` selects every test bundle when Swift runs. `--force` asks for live Swift tests even if the planner would skip them. When that skip provides no hardware selection, forcing the runner keeps every bundle and enables hardware coverage. For a planned run, the original hardware choice stands. `--tests-only` omits style. `peckish plan` describes the package graph alone.
- **Location.** Auto uses an existing local build for an ordinary full package and a private worker for a fresh checkout or a projected manifest. Use `--location shared` to keep the entire build off the caller’s checkout. Use `--location local --full` to build in the checkout even if cold. Local runs can update the original `.build` and generated files. A partial projection always requires a worker.
- **Idle local checks.** With `--full`, auto placement, existing local test products and the full CPU budget available, Peckish hands the combined Swift lanes to Codevisor directly. Codevisor manages its own pass cache. Explicit job caps, `--force`, `--tests-only`, verbose output and concurrent demand use the scheduled tasks instead. A direct run still checks the submitted changes and looks for a fresh Swift test log or a recognized planner skip.
- **Scheduled tasks.** Codevisor’s Swift formatting and lint command runs in the caller while the build branch prepares inputs. The original `scripts/test-swift.mjs` still checks the Turbo-keyed Rust framework, prepares Swift dependencies, builds test products, runs parallel bundles and runs the main-serial-executor suites. Both branches must pass. Peckish never writes a Swift test success into the caller’s native pass cache.
- **Isolation.** Each private worker reconciles Git-visible files and safe internal symlinks, including the Swift targets linked into the app. It includes the optional generated model viewer script when present. It excludes Codevisor’s reference-only `.repos` submodules. The private directory has its own Git boundary for Turbo hashing and uses the caller’s pinned Turbo executable when available.
- **Reuse.** A worker restores the originating worktree’s saved Swift Build state at the same path, or starts with another compatible build. This includes the object files, modules, database and linked products. SwiftPM validates them. Tests run on each executed request, even when two clients submit identical sources.
- **Failure.** If compilation succeeded and a test failed, the same checkout can reuse those compiled products for an identical retry. The failure still propagates and tests must run again. Other checkouts cannot inherit that failed attempt. A `busy` marker left by abnormal termination blocks reuse until the owner and nested tools have stopped. Check the path in the error before moving the marker or cache aside.
- **Coverage.** Affected mode establishes only selected coverage. Keep full checks for integration, changes to build tooling and code that reads other targets’ files at runtime. Use Codevisor’s usual commands for the macOS and iOS app builds.

### Reading a run

| Output | What it tells you |
|---|---|
| `Graph · hit` | The same supported manifest and toolchain already have a verified package graph. |
| `Location · local` | Swift uses the checkout’s original build. No worker copy is needed. |
| `native full check` | Codevisor owns both lanes. Peckish bypassed graph evaluation and worker setup. |
| `Location · shared · forked build` | A new client inherited a compatible build. Peckish kept a copy-on-write checkpoint for the previous client. |
| `resumed worktree` | Swift can continue that worktree’s saved build. A handoff can still require installing changed and deleted inputs. |
| `exact snapshot` | The private worker has matching inputs. SwiftPM still validates the state and runs requested tests. |
| `private retry` | This worktree is retrying identical inputs after a failed test. No previous test result replaces the live run. |
| `Evicted Swift state` | The worker removed an older saved tree to respect the state count or preserve disk space. |
| `Artifact hit` | A standalone SwiftPM build restored verified exported products without invoking the compiler. |
| `Inputs` | The entry count covers the Git inventory. The read counts describe files rehashed during comparison. Update counts include writes and removals. |
| `Task` | Start and end times are milliseconds since this client began. Overlapping durations should not be added. |

### Scheduling across repositories

`peckish machine` shows active reservations and commands waiting for CPU capacity. `peckish pool` also shows the local worker states. Requests waiting on a repository worker have not entered the CPU queue yet.

The scheduler coordinates participating processes under the same macOS login, including independent clones and different `PECKISH_HOME` paths. A small ticket file and an advisory lock represent each reservation. The next client reclaims abandoned tickets. Scheduling is cooperative. The budget limits admitted jobs and compiler `-j` values. Nested tools, Swift tests, unrelated processes and direct `swift` invocations can use additional threads.

New Codevisor worktrees first try a warm, available worker. Returning worktrees prefer the worker holding their successful state and can wait for it while another job runs. A short planning reservation is released before waiting on identical work or a worker. The execution graph reserves the larger of the requested compiler jobs and Codevisor’s half-machine test pool, up to the configured budget. A local build with no explicit job count can reserve idle capacity if there are no other active or announced clients. When the entire machine is available it uses Codevisor’s usual compiler parallelism. The formatter, linter and test helpers control their internal concurrency. Native Xcode builds use `-jobs` and disable parallel XCTest workers.

### Native Xcode projects on macOS

In a Git checkout with a shared scheme, use a relative project or workspace path. These examples target the host Mac. Replace the example names with the project’s own names.

```sh
peckish test --project Ledger.xcodeproj --scheme Ledger
peckish test --project Ledger.xcodeproj --scheme Ledger --only-testing LedgerTests/ReceiptTests
peckish build --workspace Suite.xcworkspace --scheme Ledger
peckish products --workspace Suite.xcworkspace --scheme Ledger
```

Peckish runs `xcodebuild` in the original worktree, keeps DerivedData private per worktree and scheme, and requests Xcode’s shared compilation cache with Swift and Clang path mapping. It disables index-store work and parallel XCTest workers. `-v` requests cache diagnostics. Look for Xcode’s `CompilationCacheMetrics` and target-specific replay messages. A task hit rate includes SDK work and does not measure time saved.

`test` runs the scheme and checks its `.xcresult` for executed tests. The next test invocation for that worktree, configuration and scheme replaces that result bundle. `warm` asks for a single `build-for-testing` to seed the shared compiler cache. `build --build-tests` also exports the resulting products.

Projects with required bootstrap, generated projects, custom paths, provisioning or test runners should use their own entry points. Do not bypass the project’s checks. Peckish’s Xcode path was exercised with a small macOS framework, a shared scheme and XCTest. See [project-specific notes](MEASUREMENTS.md#the-two-example-apps).

## What is shared

For a self-contained SwiftPM package, imagine 20 agents starting at roughly the same revision.

1. Worktrees sharing a Git common directory and relative package directory use the same pool. An existing local build can stay in place. `--location shared` forces the worker path.
2. For eligible, self-contained SwiftPM `build` requests, identical inputs, build arguments, environment and toolchain can restore a previously exported product tree. A SHA-256 inventory is checked before use. A miss, damaged blob or unsupported package takes the normal SwiftPM path.
3. Each new worker starts cold. Other clients can take a private copy of a successful build. On APFS, Peckish asks for copy-on-write clones. Swift source paths, unchanged timestamps and the build directory stay stable while the compiler runs.
4. Peckish updates the differing inputs. SwiftPM and the Swift driver decide what needs rebuilding. Each `peckish test` runs real tests. A successful `peckish build` exports its own product directory, even on a cache hit.
5. Concurrent identical build actions wait on a shared lock before worker admission. Subsequent clients recheck the result. Different edits get separate input identities, even if they change the same files.

In the [earlier extracted-package benchmark](MEASUREMENTS.md), each of 20 fresh test builds required 193 Swift file compilations. On two workers the shared run needed two sets of 193 and 18 single-file updates. All 20 different versions still had to link and run tests. Changing a public API, a manifest or a compiler flag can require much more work.

This uses the installed compiler. [Blaze](https://ix.dev/blaze/) describes reuse of individual compiled Rust functions. Peckish reuses Swift build state and compiler outputs. It has no mechanism for taking a function out of a different version of the same Swift file. The [Swift driver](https://github.com/swiftlang/swift/blob/main/docs/Driver.md) controls incremental compilation. On SwiftPM versions advertising all three flags from [SE-0547](https://github.com/swiftlang/swift-evolution/blob/main/proposals/0547-swiftpm-compilation-caching.md), Peckish also requests compilation caching, path mapping and a common store. That branch was unavailable on the tested Swift 6.4.4 toolchain.

## Configuration

Set these in the environment that launches all agents. The CPU queue is shared across repositories. The worker limit and build state are local to a Git common directory and relative working directory.

| Variable | Default | Effect |
| --- | --- | --- |
| `PECKISH_BUDGET` | active logical CPUs | Shared job budget. Reserve headroom for other apps by lowering this value. |
| `PECKISH_SCHEDULER_DIR` | private per-user directory under `/private/tmp` | Optional absolute path for the scheduling files. All agents must share the same directory. |
| `PECKISH_WORKERS` | `2` | Number of private workers in a pool, from 1 to 16. Local commands still use the machine budget. More workers require additional cold builds and disk space. |
| `PECKISH_JOBS` | `4` for SwiftPM and Xcode, budget divided by workers for Codevisor | Requested compiler jobs per invocation, capped at the shared budget. Leave unset for automatic local parallelism. |
| `PECKISH_KEEP` | `16` | Retained worktree states per worker, plus an optional SwiftPM base. Also bounds standalone product actions per pool. |
| `PECKISH_HOME` | `<git-common-dir>/peckish` | Shared root. Override with one absolute directory outside every worktree. Prefer a local APFS volume. |
| `PECKISH_LOCATION` | `auto` | `local` or `shared` overrides SwiftPM and Codevisor placement. The CLI flag takes priority. |
| `PECKISH_ARTIFACTS` | on | `off` disables direct receipt-based restoration of standalone SwiftPM build products. |
| `PECKISH_REHASH` | unset | Set to `1` to rehash all contents during comparison and snapshot validation. |
| `PECKISH_NO_GRAPH_CACHE` | unset | Set to `1` to evaluate every package graph with SwiftPM. |
| `PECKISH_MIN_FREE_GIB` | `8` | Free space required before a new Codevisor fork. Old idle trees are evicted first. The last peer and waiting clients get some headroom before [more aggressive eviction](REUSE.md#disk-pressure). This cannot bound an active build. |
| `PECKISH_COMPILER_CACHE` | automatic | `off` suppresses SwiftPM cache flags and disables Xcode compiler caching for this invocation. SwiftPM state reuse remains enabled. |

If macOS restricts XCTest access to a location such as Documents, choose a shared cache outside that protected location. For a short session on one Mac, `export PECKISH_HOME="$TMPDIR/peckish"` works for agents using the same temporary directory. Temporary files can be purged by macOS.

The regular SwiftPM and Xcode commands support `-c debug`, `-c release` and `-v`. Use the same configuration for `products`. For SwiftPM, `test` also accepts `--skip EXPR`, `--no-parallel` and the Swift Testing and XCTest enable/disable flags. Xcode accepts repeated `--only-testing` selections. Unknown flags return an error. Use the original command when custom flags are needed.

## What to trust

- Use cooperating agents, a trusted repository and the same macOS account. Build scripts, plugins, package code and tests can execute arbitrary code. Caches contain source and build artifacts. The workers do not isolate files, services, ports, credentials or network effects outside the build tree.
- A shared SwiftPM worker copies Git-visible regular files under the current package, including on-disk staged, unstaged and nonignored untracked inputs. It skips the top-level `.build` directory. Symlinks, submodules, conflicts and special files are unsupported. The Xcode command uses the original checkout, with the same Git-visible inventory for change detection.
- Use self-contained packages and pinned dependencies. Ignored generated files, external path dependencies, environment-dependent manifests, plugins with side effects, Git-derived versions and scripts expecting the original working directory can break equivalence. The worker’s absolute path can appear in diagnostics, debug information, `#filePath` and resource lookups. Recheck sensitive builds and final releases in the original environment.
- A successful command means the invoked build or test command passed for the inputs checked. Exit `3` indicates inputs changed while queued or running. Rerun the request. Exit `4` covers SwiftPM’s explicit no-match warning, a Codevisor runner with no completed Swift tests, or an Xcode result with no passed or expected-failure tests. Other tool failures propagate, including Xcode’s exit `65`. Unsupported options and setup errors usually exit `2`. Inspect the runner’s test counts for the intended coverage.
- `products` points to the last successful exported build. A failed build leaves that previous export in place. Only rely on the requested products of a successful build. Debug products can retain absolute paths. There is no support here for distributing archives, simulator farms, interactive debugging or signing workflows.
- `peckish pool` prints the cache location. The retained-state count does not bound disk usage in bytes. Exports, Xcode DerivedData and compiler caches have separate lifetimes. To reset the pool, stop all its commands and move the displayed cache directory aside. An interrupted SwiftPM job can leave a worker’s `active` directory. First confirm the compiler and tests have exited, then move that directory aside and retry. No background build daemon needs stopping.

## Verify the tool

These checks use disposable Git worktrees and Python 3.10 or newer. The Xcode fixture is included. The Codevisor integration check uses Node and a small runner fixture with real Swift tests. The [benchmark instructions](REPRODUCE.md) use the actual Codevisor runner. You can check the published measurements offline with `python3 -B Tests/check_published.py`.

```sh
python3 -B Tests/build_smoke.py
python3 -B Tests/integration_smoke.py
python3 -B Tests/codevisor_smoke.py
python3 -B Tests/progressive_smoke.py
scratch=$(mktemp -d)
xcrun --sdk macosx swiftc -swift-version 6 Sources/CodevisorRetention.swift Tests/retention_smoke.swift -o "$scratch/retention"
"$scratch/retention"
rm "$scratch/retention"
rmdir "$scratch"
python3 -B Tests/xcode_smoke.py
python3 -B Tests/smoke.py
```

The [earlier measurements](MEASUREMENTS.md) cover smaller packages and the macOS fixture. The [optional diagnostic service](DIAGNOSTICS.md) provides editor feedback through `peckish check`. It plays no part in `build` or `test`.
