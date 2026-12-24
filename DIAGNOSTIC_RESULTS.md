# Measurements for the optional diagnostic service

These experiments cover `peckish check` only. See [build and test measurements](MEASUREMENTS.md) for the actual compiler work saved.

**Use a shared Swift session for feedback during the edit loop.** An agent can catch many mistakes without emitting an updated module, compiling object files, linking or launching the app. A checkpoint still needs a real build. If an agent needs a runnable product on every pass, this approach can add overhead.

## What was measured

One Mac with 10 performance cores, four efficiency cores, 36 GiB RAM, Xcode 27.3 and Apple Swift 6.4.4. The package used the 117 Swift files from [Codevisor’s StreamMarkdown target](https://github.com/851-labs/codevisor/tree/aa674c0c1901a8006066dfe9f4a6510a1f476507/packages/swift/StreamMarkdown), plus the real MarkdownCore, DefaultBrowser and vendored CMD4C dependencies under a reduced manifest. The target used Swift 6, warnings as errors and macOS Debug. The rest of the app and tests were excluded. No third-party application source is bundled.

### 20 agents editing one of two frequently changed files

Twenty distinct edits changed a constant in either a text segmenter or an observable SwiftUI-related class. All 20 physical Git worktrees submitted CLI requests together. A single warm SourceKit session processed those edits one at a time. The build comparison replayed the same inputs through separate, previously built directories using `swift build -j 4 --target StreamMarkdown`. Each build worker kept the same file path warm between inputs. The build side copied only the necessary source content, with no extra worktree synchronization penalty. All 20 target builds succeeded each round.

| Work | Runs | Whole batch | Median completion from submission | Approx. CPU seconds per batch |
| --- | ---: | ---: | ---: | ---: |
| Peckish scoped diagnostics, one session | 3 | 4.08 s | 2.18 s | 5.21 |
| Incremental SwiftPM target builds, two directories | 3 | 20.99 s | 11.55 s | 57.82 |
| Incremental SwiftPM target builds, four directories | 1 | 13.60 s | 8.65 s | 64.04 |

The first two rows report medians across the three bursts. Their elapsed ranges were 4.00–4.21 s and 20.77–21.31 s. Increasing build concurrency reduced queue time and also raised total CPU in the single four-worker control. A separate rerun using the included benchmark on the final binary took 4.57 s and 21.85 s, respectively, for one burst with two build workers.

The timings **do not imply faster binary production**. The diagnostic path gives the agent narrower feedback and avoids building the product on intermediate passes. A workflow that always follows every check with the same build will spend more CPU.

### 20 different files and platform coverage

A second experiment touched 20 different files in the same module, inserting a local discarded integer inside a function, then changing the integer. Another pass replaced each integer with a unique unresolved identifier. The reference was already built, and all first-touch documents needed their own baseline and readiness checks.

| Work | Batch | Median reply | Approx. CPU seconds |
| --- | ---: | ---: | ---: |
| Peckish, first touch of 20 files | 9.68 s | 5.20 s | 11.23 |
| Peckish, second edit to those files | 4.53 s | 2.39 s | 6.49 |
| Peckish, 20 planted errors | 4.54 s | 2.44 s | 6.73 |
| Two warm SwiftPM directories, valid edits | 22.30 s | 12.28 s | 60.37 |

Each row here is one burst. When a build worker switched files it also restored the previous file, so the build may invalidate two files. The diagnostic service caught 19 active errors. In the remaining file the edit was under `#if !canImport(AppKit)`. Peckish returned `needs_build` for the inactive branch, including on valid edits. The macOS compiler cannot validate that path. It needs the corresponding destination.

### Deliberate counterexamples

- Renaming `StreamingWordSegmenter.isASCII` and updating its local use produced no diagnostic in that file. The untouched [caller in StreamingWordSegmentation.swift](https://github.com/851-labs/codevisor/blob/aa674c0c1901a8006066dfe9f4a6510a1f476507/packages/swift/StreamMarkdown/Sources/StreamMarkdown/Views/StreamingWordSegmentation.swift#L12) broke. Both the selected-caller probe and SwiftPM reported the missing method at line 12. The target built successfully after restoration.
- A 25-worktree burst mixed valid changes, unresolved identifiers, broken callers, consistent two-file renames and edits referencing a symbol from another worktree. All 25 produced the expected status and error where applicable, including the final binary retest in 7.32 s. The constructed examples cover specific failure modes. Accuracy on arbitrary edits remains unknown.
- In a separate fixture the test paused the server, edited an agent’s source after it submitted its snapshot, then resumed the server. The client discarded the stale diagnostics. A further 33 checks across 30 files exercised document eviction and reopening.
- The initial SourceKit experiment sometimes returned an empty report on erroneous code while the service was loading. Asking for real module settings and checking a deliberate unresolved name first avoided those observed false clears. Obtaining real options alone was insufficient in an unprepared checkout. That is why the server initializes a trusted target with SwiftPM.

## Cost and uncertainty

- First preparation in the packaged benchmark took 13.23 s on a fresh checkout. Restarting on a prepared target took about 2.6 s. These one-off costs are excluded from steady-state bursts. The 117-file test is much smaller than a whole application.
- Bare, warm SourceKit diagnostics on eight valid edits in each of two files had medians near 155 ms. The corresponding direct incremental builds took 2.09 s and 2.03 s. The CLI adds Git checks, communication and queueing. The 155 ms figure describes a single operation inside the language service.
- CPU is an approximation. Build numbers sum user and system time from child resource counters. Diagnostic totals add the CLI clients’ child counters and the measured CPU deltas of the long-lived server, SourceKit-LSP, its SwiftPM process, the observed SourceKit service and associated plug-in workers present across sampling boundaries. Short-lived XPC helpers can escape accounting. These process samples cover only the observed processes. The Python harness itself is excluded. [Raw burst results](diagnostics.csv) separate the two contributions. Blank values indicate unavailable or inapplicable counters.
- Some measurements preceded the final conditional-branch and bounded-document updates. The 20-different-file and final mixed runs tested those updates. The table for two frequently edited files includes a separate reproduction with the packaged binary. No full Codevisor or Dew app was benchmarked here.

## Reproduce the two-file wall-clock comparison

Use a trusted local Git checkout containing Codevisor commit `aa674c0c1901a8006066dfe9f4a6510a1f476507`. The script exports just the selected source directories into a temporary repository. It never edits the original checkout. It creates 20 worktrees and two or four local build directories for the experiment. Run it from the Peckish folder on a Mac that can spare the temporary disk and CPU.

```sh
./build.sh
python3 -B Tests/smoke.py
python3 -B Tests/diagnostic_bench.py /path/to/codevisor --trials 3
python3 -B Tests/diagnostic_bench.py /path/to/codevisor --slots 4
```

The reproduction script reports wall time. Its diagnostics row uses 20 simultaneous clients sharing one server. It omits live process sampling, the separate 20-file workload and the 25-case stress test.
