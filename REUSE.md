# What gets reused

An agent asks for a result at a specific Git checkout. Peckish decides which work can be reused and where Swift should run. The installed Swift compiler and the repository’s own tests make the final correctness decisions.

## Follow a Codevisor edit

One case can skip most of these steps. When a full check can use existing local products and reserve the machine’s entire normal budget immediately, auto placement calls `node scripts/check.mjs --base=REF --lanes=swift-style,swift` directly. That leaves planning, lane concurrency and pass recording to Codevisor. Peckish checks the Git submission again, verifies the new test log or confirms a native skip, and returns the command status. Custom flags and explicit compiler limits still take the scheduled route.

1. **Check the request before taking a worker.** Capture the Git base, HEAD, changed paths and dirty contents. Ask `scripts/check.mjs` for the Swift decision. A native skip can still require formatting and lint. There is no Swift worker reservation or source mirror on that path.
2. **Choose coverage and location.** Read the SwiftPM graph and identify the owning targets. Include tests that depend on those targets and their build prerequisites. Full runs retain the package. Partial runs have a worker-only manifest and verify its targets with SwiftPM. Auto favors an existing set of local test products for a full package. A private worker is needed to project a manifest without changing the caller’s files.
3. **Identify duplicate work.** In shared mode the key includes the actual Git-visible file contents, executable bits, symlink targets, build context, exact selected targets, Swift toolchain and native test options. The second identical client waits before it holds a worker or execution reservation. A producer must succeed for the next client to find a new checkpoint. The worker still invokes Codevisor’s runner and SwiftPM. A no-change build can take seconds even when no source object needs recompiling.
4. **Run independent tasks together.** Formatting and lint run in the caller. Input preparation runs alongside them. Once preparation succeeds the Swift branch can start, including native dependency setup, compilation, linking, parallel test bundles and the serial test pass. The verification step depends on both branches. Only verified success can publish a checkpoint. A branch already running when another fails can finish, but its result is never published as success.
5. **Preserve the useful state.** Each worker uses a stable absolute path. With a new worktree, Peckish can fork the previous successful state once on APFS. When the original worktree returns, Peckish exchanges whole directories with filesystem renames. Swift sees its own database and output paths again. Only one process can write that worker.

## Cache boundaries

| Stored value | Reuse condition | Fallback |
|---|---|---|
| SHA-256 of a file | Matching volume, inode, size, mode, birth time, change time and modification time in the validated file index | Read the bytes and check metadata again |
| Package graph | Supported declarative manifest, same manifest bytes and dependency pins, SDK and compiler signature | Ask SwiftPM. Dynamic and versioned manifests bypass the persistent graph cache |
| Exported SwiftPM products | Successful standalone build of an eligible self-contained package. Action and output tree both verify | Run SwiftPM on a cold or incremental worker |
| Codevisor Swift Build checkpoint | Same worker and build context. Database, linked test programs and static libraries pass their content checks | Discard damaged state. Use another compatible checkpoint or a cold build |
| Compiled Codevisor products after a failed test | Same worker, checkout, exact input key and build context. The private products pass the same checks | Discard the retry state. No other checkout can take it |
| Test pass | Only Codevisor’s existing native planner can decide to skip from its own state | Run actual tests. Peckish never supplies a cached test success |

### File tracking

The comparison still enumerates Git-visible names and checks filesystem metadata. It can therefore see additions, removals, executable-bit changes, replaced files and changes to previously dirty files without relying on a running watcher. It rehashes files with an unknown or changed identity. The worker has a separate index because a private build can modify files. Symlinks are checked on every reconciliation. A damaged index is a miss. Use `PECKISH_REHASH=1` for a full byte comparison.

Read counts refer to content hashes during comparison. Installing a changed input, reading a manifest, capturing a dirty submission, running the native tools and validating products can read additional bytes. A local full Codevisor run bypasses the worker inventory and compares the submission before and after testing. A shared run also checks the full source inventory at completion.

### Standalone SwiftPM products

A product action maps the requested inputs and command to a digest of the actual product tree, including relative names, file modes, contents and safe internal links. Objects live under `products-cas/blobs`. The build exports a private copy, so changing one agent’s executable cannot change another’s. An exact hit skips the standalone `swift build` invocation. The executable may embed absolute debug paths and is intended for this Mac.

Direct restoration applies to a conservative subset of shared `peckish build` requests. Custom targets, external dependencies, plugins, resources, non-Swift sources inside the conventional source trees, versioned or dynamic manifests, and local builds take the normal compiler path. `--target` requests always go through SwiftPM. `PECKISH_ARTIFACTS=off` disables this optimization. Build directories and task keys can contain sensitive project data. Use only trusted repositories and a single trusted account.

### Codevisor checkpoints

Swift Build’s `out/Intermediates.noindex`, `out/Products` and package build description travel together. SwiftPM checkout data, module caches, index data and Codevisor’s upstream dependency stores remain available on the worker. A transaction uses the previous active state, a matching snapshot, the last state of the same agent, or a compatible build as a starting point. The live copy is writable only by the active worker. A missing success receipt or an interrupted build cannot be treated as a successful seed.

A metadata change makes Peckish rehash the affected product. The integrity check uses file contents so a change to an extended attribute alone does not force a cold build. SwiftPM and Swift Build decide which intermediate objects can be used. The tool does not replace individual object files behind the compiler’s back. A different worktree editing the same module may still need compilation and linking. Test execution remains a major expense on already-built worktrees.

### When compilation succeeds and a test fails

The original request still fails. On a normal exit of 1 with both a completed build and a Swift Testing failure summary, the worker can save the compiled products for the same worktree. It first checks that the independent style step passed, when requested, and that the input stayed unchanged. It then moves the products out of the live workspace into one private retry slot, without publishing a successful build or test result. It can keep the prepared dependency checkouts at their original paths.

On a matching retry, Peckish restores that private slot. SwiftPM checks the build and the native runner runs the tests again. Another worktree cannot use the private slot even with identical sources. An edit by the owner, a damaged database, an incompatible context or eviction can make it unavailable. A compiler error, interruption or empty test run does not create a private retry.

### Disk pressure

Retention is bounded per worker by `PECKISH_KEEP`, including the live state. A copy-on-write clone saves initial space, but later writes to binaries and databases consume physical space. A new fork starts only if the volume has at least `PECKISH_MIN_FREE_GIB` free after reclamation. With too little space to fork, the worker can continue with one rolling build.

The worker checks existing worktree locks without waiting. When a saved tree must go, the worker first looks for the oldest idle checkout. A new allocation can reclaim the last idle state too. Completing a command is different. A brief dip below the allocation threshold should not discard the last peer that the next request could resume by renaming a directory. On completion the worker tries to keep that peer and any queued clients.

Two conditions override that preference. The worker must meet its retained-state count. It must also make room if free space falls below the allocation threshold by more than one quarter of that threshold or 4 GiB, whichever is smaller. The default thresholds are 8 GiB for new forks and 6 GiB for urgent eviction. The new benchmark harness uses 12 and 9 GiB. These are point-in-time checks. Builds can grow or another application can consume space while a command runs.

## Scheduling limits

The CPU budget is cooperative and account-wide. Short planning tickets are released before waiting for a worker. A client waiting for a matching build can keep its place without reserving compiler capacity. Independent Codevisor clients advertise demand from submission until completion. With no other demand, a local request without an explicit `PECKISH_JOBS` limit can reserve the remaining budget. A later arrival may wait for that reservation. A running compiler is never resized. With contention, the per-worker job cap and Codevisor’s own test fan-out determine the reservation.

The runner uses fixed worker paths for the same repository and package location. Cache entries are private to that user and Mac. The implementation does not distribute work, speculate about future edits or compile a single Swift function independently. The best opportunities are repeated output trees, unchanged modules and paths through the dependency graph that the edit does not touch.

## Inspect the implementation

- [Incremental comparison](Sources/BuildInputs.swift) and [file index](Sources/FileIndex.swift)
- [Dependency graph](Sources/DependencyGraph.swift) and [graph cache](Sources/GraphCache.swift)
- [Location and worker routing](Sources/BuildPool.swift), [CPU admission](Sources/Scheduler.swift) and [task dependencies](Sources/TaskGraph.swift)
- [Product verification and duplicate-work lock](Sources/Artifacts.swift)
- [Codevisor integration](Sources/CodevisorBuild.swift), [Swift Build checkpoints](Sources/CodevisorStore.swift) and [disk pressure](Sources/CodevisorRetention.swift)
- [Correctness tests](Tests/progressive_smoke.py) and [round-by-round evidence](ROUNDS.md)
