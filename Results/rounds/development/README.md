# A test failure revealed a second cold build

This directory preserves measurements from two development executables. The [main report](../../../ROUNDS.md) explains how much of the later comparison was completed. The first development executable’s SHA-256 begins with `78fbe9d52993`.

## What happened

Worktree 4 in group 1 had a successful 17.02-second SwiftPM build on revision C. `PluginAppInlineScrollTests` then reported two failed assertions. Peckish correctly returned an error. Its old cleanup path also invalidated the worker’s live compiler database and products.

The unchanged retry reported `no compatible build`. It passed, but the SwiftPM build alone took 139.50 seconds. The command took 203.70 seconds and used 1,032.50 CPU-seconds. The next worktree to resume a saved state on that worker also had an expensive build, 202.79 seconds and 784.00 CPU-seconds for the whole command. The log identifies recent worktree state but cannot assign every recompiled file to a particular invalidation.

The native baseline also had a test failure, in `ComputerUseReadBudgetTests` on worktree 3, revision B. Its unchanged retry retained the worktree’s existing products. Both original failures and their retries count in these comparisons.

[Failed tests](retry-cost/failures.csv) · [Every command in the first group](retry-cost/attempts.csv) · [Group intervals](retry-cost/periods.csv)

## Why averages hid the problem

The first two matched groups covered eight independent worktrees and 32 completed requests per method. The results include retries. Warm means revisions B, C and D combined.

| Scope | Codevisor elapsed | Earlier Peckish elapsed | Codevisor CPU | Earlier Peckish CPU |
|---|---:|---:|---:|---:|
| 8 first builds | 1,394.94 s | 758.46 s | 9,689.10 s | 5,362.25 s |
| 24 warm edits | 813.57 s | 919.61 s | 2,325.23 s | 4,031.06 s |
| All 32 requests | 2,208.50 s | 1,678.07 s | 12,014.33 s | 9,393.31 s |

The overall comparison looked positive. Warm CPU alone rose by 73.4%. Across the eight worktrees, additional variation came from the duration of the live test suites.

The earlier trial stopped at a power checkpoint after the first builds of group 3. All [37 attempts](early-full/attempts.csv) and [nine completed intervals](early-full/periods.csv) are preserved. Only the first eight worktrees had finished all four revisions at that point. The native comparison uses groups 1 and 2 of [the four-client stock run](stock-four/periods.csv). They ran Codevisor’s own checks without invoking Peckish. The other directories here contain separate [local](local-direct/summary.csv), [unchanged](unchanged/skips.csv) and [mixed](mixed/attempts.csv) experiments with the development version.

## What changed

A normal Swift Testing failure after a successful compile now leaves the products in a private slot for an identical retry from that checkout. It never writes a test pass. Previously prepared dependencies can remain at their stable paths. The [controlled failure probe](../../../Tests/round_retry.py) is available to test this behavior on a completed Codevisor pool.

## A second regression under disk pressure

The next executable, `bff26545fe97…`, had the private retry fix. I gave its workers a 16 GiB free-space threshold to leave room for writes after a copy-on-write clone. The trial began with 36.6 GiB free and reached 11.55 GiB free. Each worker held about 8.5 GiB of live Swift state by the end. Available space also varied with activity outside the run.

All 32 requests passed on their first attempt. Nonetheless the workers evicted 13 states. One checkout could finish an edit, evict the waiting checkout’s products, then regenerate the same dependencies for that checkout. For example, worktree 8’s first build evicted worktree 6’s state. Worktree 6 needed 460.43 CPU-seconds on B and evicted worktree 8’s state. That edit then cost another 424.22 CPU-seconds.

| Starting state for a warm edit | Requests | Median SwiftPM build | Median command CPU |
|---|---:|---:|---:|
| Resumed own build | 13 | 20.31 s | 98.86 s |
| Forked another build | 7 | 143.46 s | 464.63 s |
| Continued the worker’s rolling build | 4 | 189.93 s | 521.08 s |

The same eight worktrees used 4,986.34 CPU-seconds and 790.62 seconds on A, then 6,817.88 CPU-seconds and 1,621.85 seconds for B through D. That was 48.5% less CPU on A and 193.2% more on subsequent edits. The trial stopped at a power checkpoint after group 2. These observations include live test variability. Free space, timing and the executable all changed between trials, so the differences are not a controlled estimate of a single fix.

The release [checks for queued owners](../../../Sources/CodevisorRetention.swift) and allows a margin between allocating more storage and evicting a recently used state. A hard limit can still evict a useful checkpoint. The new measurement harness is configured for a 12 GiB threshold. The CLI default remains 8 GiB.

[All 32 attempts](retry-fixed/full/attempts.csv) · [Intervals](retry-fixed/full/periods.csv) · [Disk and process samples](retry-fixed/full/resources.csv) · [Local checks](retry-fixed/local-direct/summary.csv) · [Unchanged checks](retry-fixed/unchanged/skips.csv) · [Mixed checks](retry-fixed/mixed/attempts.csv)
