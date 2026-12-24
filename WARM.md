# What a returning agent pays

> These measurements use [the private-retry build](https://github.com/851-labs/peckish/tree/4aa5acc) before the latest disk-pressure fix. See [the full benchmark status](ROUNDS.md).

What happens if an agent already has a usable local `.build` when it adopts Peckish?

**Leave placement on auto and `PECKISH_JOBS` unset for this case.** With a full check and no competing demand, Peckish can hand both Swift lanes straight to Codevisor. The native runner uses its ordinary parallelism and its own success receipts. There is still a small cost for reserving the machine and checking the submitted changes.

## Warm edits on the same paths

I built two clean checkouts with Codevisor at revision B, then alternated Codevisor and Peckish on those same build directories. Each comparison used the same worktree, predecessor, production change, test change and coverage. The next revision needed real compilation. Each successful command reported 5,336 passes and 13 skips across 22 bundles.

| Same full suite | Stock elapsed | Peckish elapsed | Stock CPU | Peckish CPU |
|---|---:|---:|---:|---:|
| One agent, three edits | 128.34 s | 109.08 s | 390.56 s | 324.97 s |
| Two agents, three edits each | 138.31 s | 138.78 s | 595.11 s | 621.86 s |

These are sums of three intervals per side. For the paired run each interval ends with the slower result. Setup is excluded. The [one failure](Results/rounds/development/retry-fixed/local-direct/failures.csv) came from Codevisor’s `HeightLimitedScrollContainerTests` during the solo D edit. Its unchanged retry passed. The totals include both attempts.

**For two returning agents, elapsed time was nearly identical.** Peckish took 0.46 seconds longer in total and used 4.5% more CPU. Median paired interval time fell from 50.37 to 44.13 seconds. Both tools kept the original local builds.

The solo elapsed total fell by 15.0% and CPU by 16.8%. The retry makes that result hard to generalize. Keeping only B and C, which passed on their first attempts on both sides, gives 78.03 seconds for Codevisor and 69.03 for Peckish. CPU moved from 212.30 to 207.38 seconds. Two clean pairs are too few to establish a reliable speedup.

For the successful solo checks, I also compared each process wall time with the `Total` printed by Codevisor itself. The median time outside that timer was 0.05 seconds for the native command and 0.40 seconds for Peckish. The roughly 0.35-second difference is an estimate. Codevisor rounds its own time to tenths of a second. This gives a direct measure of launch and validation overhead even when the live tests vary.

[Matched requests](Results/rounds/development/retry-fixed/local-direct/attempts.csv) · [Summary](Results/rounds/development/retry-fixed/local-direct/summary.csv) · [Reported timers](Results/rounds/development/retry-fixed/local-direct/dispatch.csv) · [Test timings](Results/rounds/development/retry-fixed/local-direct/test-durations.csv)

### Why the default changed

The first development build divided the machine into two seven-job slots all the time. With one returning agent, that left capacity unused. A later build let a lone agent request the full machine but still repeated the planner and evaluated the package graph for a known full check. The measured build delegates a qualifying idle full request to the combined Codevisor command. When another client needs the machine, the scheduler can still split the budget.

| Development experiment | Solo elapsed change | Paired elapsed change |
|---|---:|---:|
| [Fixed seven-job cap](Results/rounds/local-fixed/summary.csv) | 12.2% slower | 21.0% faster |
| [Adaptive jobs with separate planning](Results/rounds/local-auto/summary.csv) | 4.4% slower | 21.6% slower |
| [First direct idle check](Results/rounds/development/local-direct/summary.csv) | 2.4% faster | 7.5% faster |
| [Direct checks after the retry fix](Results/rounds/development/retry-fixed/local-direct/summary.csv) | 15.0% faster with a stock retry | 0.3% slower |

Each percentage compares a version with its own stock run. These are different sessions with variable background work and test duration. No totals combine different versions.

## Nothing changed

I primed one native pass through the measured build and rotated three commands on the same inputs three times each. Codevisor’s success receipt was retained throughout. All nine commands recognized the native skip. No new Swift build ran. The test log retained its file identity, size, modification time and SHA-256.

| Same inputs | Median elapsed | Median CPU |
|---|---:|---:|
| Stock Codevisor | 0.23 s | 0.36 s |
| Peckish full | 0.73 s | 1.33 s |
| Peckish affected | 0.82 s | 1.58 s |

**Codevisor is faster on this no-change path.** It already knows how to skip work. Peckish still captures the submission and checks it again. The direct path confirms a native skip when no new test log appears. The affected path asks the planner before handing off style. The optimization saves a trip through the worker and avoids running Swift tests. It does not eliminate the cost of wrapping an already-cheap command.

[Live priming run](Results/rounds/development/retry-fixed/unchanged/prime.csv) · [Nine skips](Results/rounds/development/retry-fixed/unchanged/skips.csv)

## A mix of new and returning worktrees

Four pairs arrived in succession. Each pair included a warmed full checkout and a client using affected targets. All four full checks stayed local. The other two clients started without a local build and alternated on one worker. The same 14-job budget covered both branches.

| Shared client | Starting state | Source hashes read | Worker hashes read | Entries installed or removed | SwiftPM build | Command |
|---|---|---:|---:|---:|---:|---:|
| 20, first edit | Cold | 11,937 | 0 | 11,948 | 45.27 s | 90.87 s |
| 17, first edit | Forked | 11,937 | 8 | 5 | 25.05 s | 44.21 s |
| 20, next edit | Resumed | 2 | 0 | 5 | 6.88 s | 13.99 s |
| 17, next edit | Resumed | 2 | 0 | 5 | 6.57 s | 16.55 s |

The index still checked metadata and enumerated 11,948 entries per shared client. Only the two changed source files needed fresh content hashes on return. The worker removed the outgoing agent’s two files, installed the incoming agent’s two files and updated the projected manifest. Both returning clients hit the original and projected package graph caches. Client 20 ran 33 tests and client 17 ran 829. This is a routing and reuse check. The two clients have different coverage, so their times do not measure a speedup against each other.

For the four local checks, Peckish passed the existing products to SwiftPM without copying the source tree. SwiftPM reported 9.62 to 25.72 seconds of build time. The end-to-end commands took 24.25 to 44.09 seconds, including the live suites.

[Routing and file counts](Results/rounds/development/retry-fixed/mixed/attempts.csv) · [Pair intervals](Results/rounds/development/retry-fixed/mixed/periods.csv) · [Per-command test durations](Results/rounds/development/retry-fixed/mixed/test-durations.csv) · [Reproduction](REPRODUCE.md)
