# Optional SwiftPM diagnostics

For a runnable build or real tests, start with [the build commands](README.md). The commands on this page only provide editing feedback.

**One Swift language service for a group of local Git worktrees.** An agent runs `peckish check` for quick feedback as it edits a Swift package. The server checks a few files in memory and reports the exact scope. Each agent still runs the repository’s normal build and tests at a checkpoint.

This prototype is for trusted SwiftPM packages on macOS. It uses SwiftSyntax and SourceKit-LSP from the active Xcode toolchain. There is no external service, global installation or always-on daemon. [Read the experiments and tradeoffs](DIAGNOSTIC_RESULTS.md).

## Try it without touching your project

The local `peckish` executable was built on Apple silicon with Xcode 27.3 and Apple Swift 6.4.4. It links the active toolchain’s host libraries. To build from source or after changing Xcode, run these commands from this folder. The smoke test uses Python 3 and makes a temporary Swift package, two worktrees and a local server, then removes the test fixture.

```sh
./build.sh
./peckish --help
python3 -B Tests/smoke.py
```

## Use it with agents

1. Choose a trusted package, one target and a clean Git worktree at the revision the agents share. Keep the Peckish folder outside that package. In the following example, replace the paths and target with your own. If the repository is a monorepo, enter the directory containing the relevant `Package.swift`.

```sh
PK="/absolute/path/to/Peckish/peckish"
cd "/path/to/clean-reference/package"
"$PK" serve --target MyLibrary --jobs 4
```

2. Leave this process in the foreground. It runs `swift package describe` and one ordinary `swift build -j 4 --target MyLibrary` in the reference worktree. This can resolve dependencies and run package code, build tools and macros. It warms SourceKit and waits for a real semantic diagnostic before advertising readiness. It creates no Git worktrees itself. Use a separate reference checkout if you also edit your main checkout.

3. In each agent’s own worktree, use the **same package subdirectory** and the same executable. The Git common directory and subdirectory identify the session. Agents can have different commits and uncommitted changes relative to the reference revision. Staged changes are included as they appear on disk.

```sh
PK="/absolute/path/to/Peckish/peckish"
cd "/path/to/agent-worktree/package"
"$PK" status
"$PK" check --json
```

4. At a checkpoint use `peckish test` for a supported package or run the repository’s normal commands from that agent’s worktree. When the team changes base or target, stop the server and restart it on the new clean base. You can stop it with Ctrl-C or `"$PK" stop` from any matching worktree.

## Instructions for an agent

> Run `peckish check --json` after a coherent Swift edit in the package directory. Fix actionable errors and inspect `probed` for coverage. If the result is superseded, rerun against your current edit. For unsupported edits, unconfirmed platforms or a service failure, use the normal build for the relevant destination. Always run the required build and tests before reporting completion. Avoid running a full build immediately after every exploratory diagnostic check.

| Exit | Status for check | Meaning |
| --- | --- | --- |
| 0 | `no_issues_in_scope` | SourceKit returned no errors in the listed files under the reference configuration. Warnings can still appear. |
| 1 | `issues` | SourceKit reported errors. Locations use one-based lines and UTF-16 columns. |
| 2 | `needs_build` or `unavailable` | Use normal verification. Partial diagnostics may still be present. |
| 3 | `superseded` | A snapshot changed during the check. Old diagnostics were discarded. |

`buildVerified` is always false. A successful status or stop command also exits 0. The JSON `snapshot` identifies this session and the exact patch, so it is meaningful only within that server session. `serverMs` measures work after dequeue. `elapsedMs` also includes most client setup and waiting.

## What it does

- One serial server accepts local requests through a user-private Unix socket. It prepares the package once. The client compares files against the server revision and sends the full contents of modified Swift sources. It repeats the comparison after the reply. The service restores or replaces the preceding agent’s in-memory documents before each diagnostic request. It holds at most 24 documents open.
- SwiftSyntax compares function signatures and indexes identifier tokens from the reference target. A rename or changed signature can pull in unchanged files mentioning the old or new name. This is a conservative way to find possible callers. A build is still required for interface changes, even when the selected callers pass.
- SourceKit must supply real compiler options for the selected module. On first opening a file, Peckish injects a temporary unresolved name in memory and checks that the service diagnoses it. It also asks the compiler which conditional branches it selects by replaying their directives with temporary markers. It restores the original, checks for baseline errors, and only then installs the agent’s edits. No probes or agent edits are saved to the reference sources.
- If a changed conditional branch is inactive or unconfirmed, the response directs the agent to verify the matching build destination. The selected toolchain still controls the meaning of flags, platform and available imports.

## Boundaries

- One host Debug SwiftPM target per package session. No Xcode scheme or iOS destination selection, executable generation for edits, linking, signing, hot reload or test execution. The build commands support macOS Xcode schemes separately.
- Up to eight modified existing source files, two million bytes of edited source, 12 probed files per check and 48 conditional clauses per file for branch detection. The server can decline broad changes. New, deleted, untracked or unrelated changed package files generally require a build. Keep the reference package clean. Restart after toolchain, environment or dependency changes.
- The Git comparison is scoped to this package directory. Ignored files, generated state, local dependencies outside it, environment differences, alternate destinations and macro side effects may be invisible. Macro expansions, type inference, overloads and conformances can affect code outside the reported files. An edit made after the client’s final comparison can also supersede a result.
- This is intended for cooperating agents under one trusted macOS account. SourceKit and SwiftPM can run code. There is no sandbox between agents. A local session has a lock, socket and temporary metadata under the system temporary directory. Stopping removes the socket and metadata. A small lock file and reference SwiftPM build products can remain.
- The SourceKit compiler-options request and the toolchain’s SwiftSyntax libraries can change between toolchains. If compatible settings or semantic readiness cannot be confirmed, Peckish declines the check. The server exits on a compiler-session failure so another agent cannot inherit a partially applied edit.

[SourceKit-LSP background indexing](https://github.com/swiftlang/sourcekit-lsp/blob/main/Contributor%20Documentation/Background%20Indexing.md) explains module preparation and indexing. The [SourceKit-LSP protocol extensions](https://github.com/swiftlang/sourcekit-lsp/blob/release/6.3/Contributor%20Documentation/LSP%20Extensions.md#workspace_sourcekitoptions) document the experimental compiler-option request. [Swift’s driver model](https://github.com/swiftlang/swift/blob/main/docs/Driver.md) describes the compiler’s handling of other files in a module.
