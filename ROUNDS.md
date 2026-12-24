# Codevisor benchmark status

**The latest build passed the regression suites. Its full four-round performance comparison is incomplete.** The numbers below identify the code behind each experiment. Tests ran on one Apple silicon Mac in real Git worktrees at [Codevisor `aa674c0`](https://github.com/851-labs/codevisor/tree/aa674c0c1901a8006066dfe9f4a6510a1f476507). Scripted clients supplied independent changes. The stock command was `node scripts/check.mjs --base=HEAD --lanes=swift-style,swift`.

## Completed comparison with 20 worktrees

The earlier [one-round implementation](https://github.com/851-labs/peckish/tree/c2a942c) ran one new production edit and a behavior test in each of 20 worktrees. The checkouts began without Swift builds and used prepared dependency stores. The full run matched all 106,720 passes and 260 skips across 440 bundle executions. Selecting affected targets intentionally ran fewer tests.

| Earlier experiment | Elapsed until last result | Total CPU | Elapsed saved | CPU saved |
|---|---:|---:|---:|---:|
| Codevisor | 45m 10s | 6h 26m 24s | — | — |
| Peckish full | 24m 10s | 2h 32m 51s | 46.49% | 60.44% |
| Peckish affected, 122 bundles | 17m 11s | 2h 01m 56s | 61.95% | 68.44% |

[Method and caveats](CODEVISOR.md) · [Batch totals](Results/batches.csv) · [Coverage](Results/coverage.csv) · [Per-worktree timings](Results/agents.csv)

## Repeated edits

The [workload](Results/rounds/inputs.csv) defines 80 production and test pairs across 13 modules. Revision A adds a feature, B adds an empty-input fallback, C normalizes leading whitespace and D changes the function signature and the test’s call site. The [plans](Results/rounds/plans.csv) list selected targets. A new test prints a different expected result for every revision.

The matched development trials submitted groups of four to two workers. The table uses only the first eight worktrees that completed all four revisions in every arm. Elapsed time sums the intervals through the last result of each group. CPU sums user and system processor time across all commands, including retries. Warm means the next three edits, whether or not the worker still held their previous builds.

| Matched development run | First builds, elapsed | First builds, CPU | 24 warm edits, elapsed | 24 warm edits, CPU |
|---|---:|---:|---:|---:|
| [Codevisor](Results/rounds/development/stock-four/periods.csv) | 1,394.94 s | 9,689.10 s | 813.57 s | 2,325.23 s |
| [Before private retries](Results/rounds/development/early-full/periods.csv) | 758.46 s | 5,362.25 s | 919.61 s | 4,031.06 s |
| [With private retries under disk pressure](Results/rounds/development/retry-fixed/full/periods.csv) | 790.62 s | 4,986.34 s | 1,621.85 s | 6,817.88 s |

These trials exposed two reasons warm work could regress. [The first implementation](https://github.com/851-labs/peckish/tree/785a51b) discarded compiled products after a failed test. [The second](https://github.com/851-labs/peckish/tree/4aa5acc) could evict the next waiting client’s build when storage became tight. Running out of space to retain useful work can outweigh the first-build savings. Machine load, free space and test duration varied between runs. These data do not isolate the effect of either change.

The [current implementation](REUSE.md) preserves a private retry for the same worktree and prefers to evict idle states. A live three-client test verified that the waiting checkout resumed. The [regression record](Results/rounds/release-checks.txt) also covers 9,144 retention cases. The separate [local comparison](WARM.md) used an earlier build and measured the cost of adopting Peckish with existing Swift products.

## What remains unmeasured

The first development trial completed 36 requests, the second completed 32, and stock completed 48. All attempts are preserved in [the development evidence](Results/rounds/development/README.md). The matched comparison restarted in pairs when four native build trees no longer fit on disk. Only [four stock requests](Results/rounds/development/native-pair/periods.csv) finished before that run stopped. There is no paired performance estimate for the newest code or complete 20-client, 80-request queue result yet.

Run `python3 -B Tests/check_published.py` to verify the published data offline. [Reproduce the full experiment](REPRODUCE.md) in a new lab. The scripts keep local logs separate from compact evidence and compare test fingerprints by bundle and invocation.

[Earlier graph and caching study](Research/Codevisor-study/README.md) · [Earlier architecture walkthrough](Research/Peckish-walkthrough/README.md)
