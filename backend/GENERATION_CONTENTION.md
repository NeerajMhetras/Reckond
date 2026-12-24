# Phase 6.2 — persistent generation tracking decision

**Accepted with three performance exceptions.** Retain deferred tracking at
`b642df19a702`. The controlled comparison passed **9 of 12** configurations.
The original maximum 10% loss per configuration was **not fully satisfied**.
These are accepted technical debt for Phase 10. No further performance
investigation or benchmark rerun is required for Phase 6.2 closure.

| Controlled throughput change vs baseline | 1 worker | 2 workers | 4 workers |
|---|---:|---:|---:|
| Ordinary | −9.42% | **−12.46%** | −2.22% |
| Large metadata | −2.93% | −4.79% | −3.36% |
| Forced duplicate | −7.06% | **−20.64%** | **−28.64%** |
| Prefiltered | −2.74% | +19.64% | +18.03% |

Four-worker ordinary ingestion retained **97.78%** of baseline throughput
(13,888 vs 14,203.3 titles/s). Logged waits fell **99.31%** from 3,063
on immediate tracking to 21 on deferred tracking. The old implementation
delivered 2,150.6 titles/s. Controlled concurrent runs recorded no deadlocks.
Wait counts reflect the logging threshold. The SQL workload excludes provider
and application overhead. The causes of all residual losses are unresolved.
Phase 10 owns any further profiling, including commit costs, worker imbalance
and long-term storage churn.

### Closure correctness checks

The sole Alembic head follows `33dbde472556 → ece1d237e01d → b642df19a702`.
The successor preserves counters, epoch and account revisions. The page
transaction includes the version, status, owner and live-lease check.
A rejected checkpoint aborts the page including its generation changes.

A disposable PostgreSQL 18.7 single backend committed 100 mixed pages
(2,000 titles and 100 rating inserts, updates or deletes). Every commit
matched expected global counters, active preference, account identities,
epoch, empty pending table, checkpoint and positive lease. Final catalog,
content and ratings were 102, 102 and 101. Preferences were 101 and 1.
An expired lease rejected page 101 and preserved the totals and queue.
All 15 focused migration and snapshot tests passed. The expanded suite
collects 188 tests. Single-user mode cannot exercise concurrent deadlocks.
Local verification includes
two independent worker owners and a rating writer with no retries. Unix
socket binding was denied here. See the [closure runbook](RECOMMENDATION_INFRASTRUCTURE.md#phase-62-closure-runbook).

All subsequent investigation notes, commands, tentative decisions and test
counts are historical. The decision above supersedes earlier open gates.

## Phase 6.2.2 — deferred generation validation (historical)

## Implementation and validation

The additive migration `alembic/versions/b642df19a702_defer_recommendation_generations.py`
follows `ece1d237e01d` (parent `33dbde472556`). It replaces statement trigger
bodies and drains transaction-local changes from a logged, restricted table
at deferred constraint execution. Existing inspection SQL, epoch, counts and
account incarnations remain intact. `alembic/env.py` excludes this internal
table from autogeneration. See [recommendation infrastructure](RECOMMENDATION_INFRASTRUCTURE.md)
for locking, rollback, security, maintenance and downgrade details.
`app/recommendation/generations.py` documents the writer visibility caveat.
Inspection behavior is unchanged.

Within `tests/`, `test_generation_migrations.py` targets the successor and
checks populated round trips, mixed changes, savepoints, immediate mode,
missing state, role access and cleanup alongside existing projection, cascade,
identity and fencing tests. `test_recommendation_generations.py` expects one
advance per committed worker page. `test_generation_prototypes.py` includes
the actual successor in reverse commit and pinned reader tests.
`generation_prototypes.py` and `benchmark_generation_prototypes.py` add an
explicit final variant using unmodified Alembic SQL and check the queue
after each workload. `report_generation_benchmark.py` summarizes raw files.

PostgreSQL 18.7 single-user mode ran rendered migrations on fresh disposable
clusters. Ten production migration tests passed, including rollback to a
savepoint after draining markers and reuse of the same connection. The full
suite collected before adding that last case had 130 passes,
8 failures and 47 setup errors, all 55 blocked at Unix socket bind. A temporary
10 ms selector polling cap outside the repository allowed asyncio tests to
progress after the ordinary run stalled. Both concurrent benchmark starts
failed on the baseline with `could not bind Unix address "/tmp/tmpi68aqcil/.s.PGSQL.5432": Operation not permitted`
(two workers, four had a different temporary directory), followed by
`FATAL: could not create any Unix-domain sockets`. No final multi-worker
observations exist here. Local online Alembic, reverse commit visibility,
concurrent workers, real duplicate races and full suite acceptance remain open.
Measure sustained mixed rating, cascade and ingestion loads including lease
margin, WAL and vacuum before rollout.

## Reanalysis of Phase 6.2.1

All three 49-record files contained seven complete rotations. Initially base,
global, deferred, shard8, shard16, shard32, shard64, then rotate left one per
trial. Each occupied each position once. Deferred followed base by two slots
cyclically. This balances positions but does not pair adjacent runs or remove
drift. Scenario order always ordinary, large, forced duplicate, prefiltered
in one cluster per variant/trial. All use the same generated SQL, disjoint
worker identities, five warmups and 40 timed 20-title pages per worker.
Large uses 50 cast and 50 crew per title versus five each. The forced case
replays the first ordinary page even during warmups. Prefiltered represents
an already filtered page with only a fenced job update. Neither measures
provider calls, filtering cost or full worker throughput.

Single-worker rates use summed server clock intervals spanning BEGIN through
COMMIT. Concurrent rates divide total attempted titles by earliest post-barrier
start to latest finish, including scheduling gaps and commit round trips.
Page samples use monotonic client timers there. Process launch, connection,
seed and warmups are outside both timed intervals. Restart effects on caches,
WAL and CPU frequency may persist. A late worker can dominate a short run.
Lock logs cover waits exceeding the 1 ms diagnostic threshold after warmups.
Acquisition durations can overlap and cannot simply be subtracted from elapsed
time. No CPU scheduling trace, lock identity per sample or WAL timeline is
available in these files.

| Historical throughput in trial order | Base | Deferred prototype |
|---|---|---|
| 2 ordinary | 8425, 8468, 9202, 9358, 9384, 9221, 9006 | 8273, 8360, 8121, 8227, 8472, 8560, 6656 |
| 2 forced | 110204, 110105, 107713, 113937, 66786, 50051, 80152 | 72389, 105324, 77314, 102322, 81017, 79044, 88809 |
| 4 prefiltered | 265653, 205196, 242327, 346912, 224750, 178175, 285376 | 193732, 269193, 174401, 192978, 149680, 229307, 148008 |

* **2 ordinary, −10.10%.** Slower in all seven rotations. Median run
  grew from 173.88 to 193.41 ms. Every deferred run logged one wait
  (4.85–8.46 ms), base none. Both workers' slowest pages consistently fell
  within measured pages 37–40. Trial seven had 18.01 ms difference in summed
  worker times but the smallest logged wait. A real overhead signal remains.
  The data cannot separate trigger work, shared counter queuing, storage stalls
  and scheduling. The last trial alone cannot explain the loss.
* **2 forced, −24.78%.** Median duration 14.85 to 19.75 ms. Empty transition
  trigger cost is plausible. Neither variant logged waits. Deferred was faster
  in the last three trials as base slowed. Base worker time differences reached
  15.46 ms. Deferred p95 was lower despite worse median throughput.
* **4 prefiltered, −20.36%.** Median duration 13.21 to 16.58 ms, zero waits,
  no tracked DML. Deferred won two rotations. Within-run worker time spread
  reached 12.39 ms. Direct trigger execution is excluded. Prior scenario state,
  scheduling and commit I/O remain plausible. The two-worker prefiltered gain
  of 35.42% also cautions against assigning short-run variation to tracking.

All three misses stand. Exact causes are unresolved. Repeat the prescribed
matrix on an idle host first. Separately alternate baseline and final order
with 400 measured pages, use identical preseeded duplicate-only clusters
and a base/base control, and collect per-worker start/end, CPU run queue,
commit timings, WAL deltas and blocker logs around late ordinary pages.
Keep those diagnostics separate from the gate.

## Reproduce locally

Run from the repository root as a non-root user with PostgreSQL tools on PATH.
The tests start private clusters. The benchmark refuses to overwrite results.

```bash
cd backend
source .venv/bin/activate
python -m alembic heads
python -m pytest -q tests/test_generation_migrations.py
python -m pytest -q tests
mkdir -p benchmark-results
out=$(mktemp -d benchmark-results/phase622-repeat-XXXXXX)
for workers in 1 2 4; do
  python tests/benchmark_generation_prototypes.py --workers "$workers" \
    --trials 7 --pages 40 --variants base global final \
    --output "$out/workers-$workers.jsonl" || break
done
python tests/report_generation_benchmark.py "$out"/workers-*.jsonl
python tests/report_generation_benchmark.py benchmark-results/phase621-workers-*.jsonl
```

## Measurements

Rates use the median and population SD across seven trial rates. Change uses
the ratio of medians. Page median and inclusive p95 pool timed pages. Bumps
are checked by aggregate generation totals per affected global source per
page including warmups. Snapshot samples time the same four scalar subqueries
inside PostgreSQL, 200 per trial after ten warmups. Base has no snapshot.
Dashes denote unavailable instrumentation or inapplicable metrics. Single-user
runs have no competing sessions. Wait counts, summed logged acquisition ms
and deadlocks are totals across seven trials.

### Final single-worker comparison

The isolated run cleared the single-worker threshold in all four cases.
Final snapshot median/p95 changed by +1/+5 µs versus original tracking.
Two other seven-trial runs are preserved. The first implementation
(`phase622-workers-1.jsonl`, separate inserts and separate marker read/delete)
lost 21.27% on ordinary ingestion. The optimized version
(`phase622-final-workers-1.jsonl`) lost 11.93%. Both overlapped test work
during part of the run. The isolated repeat was scheduled before the second
run completed. These measurements cannot attribute the difference to the SQL
optimization alone. Reconfirm the gate under controlled load.

### phase622-isolated-workers-1.jsonl

global snapshot median/p95 [10.0, 11.0] µs.

final snapshot median/p95 [11.0, 16.0] µs.

| Scenario | Variant | Median titles/s | SD | Change | Page median/p95 ms | Waits / total ms | Deadlocks | Bumps |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| ordinary | base | 5202.0 | 258.9 | +0.00% | 3.724/4.758 | — | — | — |
| ordinary | global | 4691.3 | 229.4 | -9.82% | 4.161/5.216 | — | — | 6 |
| ordinary | final | 4755.5 | 283.9 | -8.58% | 4.165/5.423 | — | — | 1 |
| large | base | 758.5 | 13.4 | +0.00% | 25.906/30.680 | — | — | — |
| large | global | 745.8 | 8.7 | -1.68% | 26.255/29.620 | — | — | 6 |
| large | final | 742.7 | 11.6 | -2.08% | 26.451/29.438 | — | — | 1 |
| duplicate | base | 83812.7 | 3724.2 | +0.00% | 0.231/0.288 | — | — | — |
| duplicate | global | 77403.5 | 2486.4 | -7.65% | 0.247/0.296 | — | — | 0 |
| duplicate | final | 81397.4 | 1024.9 | -2.88% | 0.241/0.271 | — | — | 0 |
| prefiltered | base | 130658.6 | 5229.8 | +0.00% | 0.146/0.189 | — | — | — |
| prefiltered | global | 137755.3 | 7272.1 | +5.43% | 0.145/0.178 | — | — | 0 |
| prefiltered | final | 133730.9 | 4660.3 | +2.35% | 0.145/0.178 | — | — | 0 |

## Historical comparisons from the supplied JSONL

Deferred below is the prototype. No final concurrent result is inferred.

### phase621-workers-1.jsonl

global snapshot median/p95 [10.0, 14.0] µs.

deferred snapshot median/p95 [11.0, 14.0] µs.

| Scenario | Variant | Median titles/s | SD | Change | Page median/p95 ms | Waits / total ms | Deadlocks | Bumps |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| ordinary | base | 5311.6 | 253.8 | +0.00% | 3.720/4.466 | — | — | — |
| ordinary | global | 4819.2 | 262.8 | -9.27% | 4.161/5.276 | — | — | 6 |
| ordinary | deferred | 4874.5 | 192.4 | -8.23% | 4.042/5.095 | — | — | 1 |
| large | base | 766.3 | 21.4 | +0.00% | 25.905/28.010 | — | — | — |
| large | global | 731.6 | 19.1 | -4.53% | 26.693/30.430 | — | — | 6 |
| large | deferred | 759.7 | 20.2 | -0.86% | 26.087/28.936 | — | — | 1 |
| duplicate | base | 78202.7 | 8395.3 | +0.00% | 0.245/0.369 | — | — | — |
| duplicate | global | 75724.8 | 2724.3 | -3.17% | 0.258/0.345 | — | — | 0 |
| duplicate | deferred | 78807.0 | 18500.1 | +0.77% | 0.251/0.817 | — | — | 0 |
| prefiltered | base | 127462.2 | 7401.4 | +0.00% | 0.151/0.202 | — | — | — |
| prefiltered | global | 136361.3 | 2706.8 | +6.98% | 0.143/0.164 | — | — | 0 |
| prefiltered | deferred | 129199.6 | 10665.4 | +1.36% | 0.154/0.197 | — | — | 0 |

### phase621-workers-2.jsonl

global snapshot median/p95 [11.0, 15.0] µs.

deferred snapshot median/p95 [11.0, 12.0] µs.

| Scenario | Variant | Median titles/s | SD | Change | Page median/p95 ms | Waits / total ms | Deadlocks | Bumps |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| ordinary | base | 9201.7 | 373.7 | +0.00% | 4.279/5.583 | 0 / 0.00 | 0 | — |
| ordinary | global | 3639.9 | 598.1 | -60.44% | 10.445/22.173 | 553 / 3016.41 | 0 | 6 |
| ordinary | deferred | 8272.8 | 603.4 | -10.10% | 4.545/6.659 | 7 / 49.13 | 0 | 1 |
| large | base | 1318.2 | 43.3 | +0.00% | 30.133/35.257 | 0 / 0.00 | 0 | — |
| large | global | 730.7 | 30.7 | -44.56% | 54.358/66.706 | 552 / 15226.21 | 0 | 6 |
| large | deferred | 1291.3 | 39.4 | -2.04% | 30.626/36.185 | 12 / 67.34 | 0 | 1 |
| duplicate | base | 107713.1 | 23662.7 | +0.00% | 0.311/0.874 | 0 / 0.00 | 0 | — |
| duplicate | global | 93192.8 | 20109.1 | -13.48% | 0.357/0.873 | 0 / 0.00 | 0 | 0 |
| duplicate | deferred | 81016.8 | 11826.8 | -24.78% | 0.349/0.729 | 0 / 0.00 | 0 | 0 |
| prefiltered | base | 107779.2 | 34598.1 | +0.00% | 0.237/0.577 | 0 / 0.00 | 0 | — |
| prefiltered | global | 117584.0 | 23339.7 | +9.10% | 0.281/0.567 | 0 / 0.00 | 0 | 0 |
| prefiltered | deferred | 145950.4 | 28718.5 | +35.42% | 0.219/0.423 | 0 / 0.00 | 0 | 0 |

### phase621-workers-4.jsonl

global snapshot median/p95 [11.0, 14.0] µs.

deferred snapshot median/p95 [11.0, 12.0] µs.

| Scenario | Variant | Median titles/s | SD | Change | Page median/p95 ms | Waits / total ms | Deadlocks | Bumps |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| ordinary | base | 13769.7 | 1645.9 | +0.00% | 4.973/8.302 | 0 / 0.00 | 0 | — |
| ordinary | global | 2366.2 | 309.0 | -82.82% | 28.331/64.042 | 3058 / 24323.36 | 0 | 6 |
| ordinary | deferred | 13612.6 | 1001.5 | -1.14% | 5.118/8.450 | 21 / 138.94 | 0 | 1 |
| large | base | 2210.7 | 135.3 | +0.00% | 34.489/51.851 | 0 / 0.00 | 0 | — |
| large | global | 529.6 | 20.3 | -76.04% | 133.062/310.135 | 3089 / 115939.47 | 0 | 6 |
| large | deferred | 2229.8 | 117.5 | +0.86% | 34.399/49.721 | 48 / 280.29 | 0 | 1 |
| duplicate | base | 164522.9 | 33227.2 | +0.00% | 0.413/0.784 | 0 / 0.00 | 0 | — |
| duplicate | global | 165978.4 | 24345.3 | +0.88% | 0.375/0.714 | 0 / 0.00 | 0 | 0 |
| duplicate | deferred | 154670.4 | 18653.5 | -5.99% | 0.407/0.838 | 0 / 0.00 | 0 | 0 |
| prefiltered | base | 242327.2 | 51755.7 | +0.00% | 0.238/0.460 | 0 / 0.00 | 0 | — |
| prefiltered | global | 289748.4 | 54811.3 | +19.57% | 0.236/0.456 | 0 / 0.00 | 0 | 0 |
| prefiltered | deferred | 192978.0 | 40294.2 | -20.36% | 0.285/0.591 | 0 / 0.00 | 0 | 0 |

---

The following original investigation is retained for historical context. Its pending decision and verification status have been superseded above.

# Phase 6.2.1 — generation contention investigation

**Decision pending.** Test deferred updates first on a socket-capable host.
No application or migration changes are part of this experiment. The hard
gate remains at most 10% throughput loss against the pre-tracking revision
for each workload at 1, 2 and 4 workers, with correct counters, no unexplained
deadlocks and passing regressions. No design has cleared all gates.

## Original local evidence supplied for review

Seven trials of 40 measured pages per worker. Rates are titles per second.
These measurements are separate from the sandbox sample below.

| Workers | Ordinary parent → global | Reported loss | Large parent → global | Reported loss |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 4,817.61 → 4,389.57 | 8.88% | 727.45 → 703.17 | 3.34% |
| 2 | 8,430.36 → 3,546.55 | 57.93% | 1,269.46 → 682.44 | 46.24% |
| 4 | 13,396.83 → 2,666.68 | 80.09% | 2,144.95 → 556.85 | 74.04% |

At four workers, ordinary p95 rose from 8.06 to 59.71 ms and large-credit
p95 from 53.23 to 274.49 ms. Two-worker ordinary and large cases recorded 88
wait messages per trial, four-worker cases approximately 469–520. Parent and
duplicate workloads recorded none. No deadlocks were reported.

## Where the page becomes serialized

1. `app/services/ingestion_worker.py:41–68` filters identities and fetches
   details first, then runs persistence and checkpointing inside one transaction.
2. `app/services/bulk_media_service.py:372–382` inserts entertainment. The
   first nonempty transition set invokes `rec_media` in
   `alembic/versions/ece1d237e01d_recommendation_generations.py:163–173`.
   Lines 89–96 emit UPDATEs of catalog followed by content. Each UPDATE
   changes non-key columns, taking a conflicting row lock until transaction
   end. Ratings and user preferences are outside this movie write path.
3. The transaction still has details, lookups, associations and credits to
   process (`bulk_media_service.py:416–515`). The synthetic page has six
   affected statements, each advancing both counters. Updating the same
   rows again adds tuple versions, trigger time and WAL. The original lock
   survives even if all five subsequent increments are removed.
4. The conditional progress write checks version, ownership and lease
   (`app/services/ingestion_job_service.py:99–112,159–168`). Only commit
   or rollback ends the normal page lock interval. A waiter may consume
   its lease before reaching the checkpoint.

In a disposable PostgreSQL 18.7 cluster, after the first INSERT both
catalog and content had the current transaction's xmin. The ratings row
did not. The transaction held a granted relation RowExclusiveLock, which
disappeared on rollback. That table lock is compatible with other writers.
The contested resource is the row version. The transaction statistics view
reported 12 generation tuple updates for each page. The test uses xmin only
to identify writes in a fresh cluster, never for freshness.

| Diagnostic | Ordinary | Large credits |
| --- | ---: | ---: |
| Median time from after first insert to before commit, 20 pages | 4.071 ms | 26.163 ms |
| Median EXPLAIN ANALYZE time for six insert triggers, 10 pages | 0.391 ms | 0.493 ms |
| Median for the last five trigger executions, 10 pages | 0.309 ms | 0.409 ms |

The first interval is an instrumented portion of lock residence, excluding
the beginning of the trigger and commit itself. EXPLAIN timing includes
transition checks and trigger execution. It cannot isolate the UPDATE alone.
The repeated triggers represent a material fraction of ordinary page work
and a smaller fraction on large pages. The early lock explains why expensive
credit inserts determine how long other writers can be delayed. The sandbox
could not directly observe a second blocked backend. The local blocker test
checks NOWAIT separately for each row and verifies an actual waiting INSERT
with pg_locks and pg_blocking_pids.

### Benchmark fidelity

`tests/benchmark_generation_ingestion.py:25–59,83–115` uses disjoint title
IDs, preseeded lookups, synthetic SQL and a distinct job per worker. It
reproduces early counter writes and late checkpointing. It omits ORM round
trips, dynamic lookup creation, production conflict targets and RETURNING,
network fetches, heartbeat and lease renewal. It checks committed fixture
totals after the run. Production raises on an unmatched checkpoint and rolls
back the page. A synthetic failed checkpoint must invalidate the trial.

The old count of "still waiting for" messages includes warmups and all lock
types over a 1 ms logging threshold. A page can wait on several locks,
including a tuple queue and a transaction ID. Counts above page count are
possible. The counter does not identify the blocker, count distinct waiting
transactions, include every short wait or report elapsed time. The original
deadlock field was a constant for completed concurrent trials.

The experimental harness takes a log offset at the post-warmup barrier,
records logged waits and parses acquisition durations separately. Their
sum is worker wait time, potentially overlapping across workers. It captures
only waits PostgreSQL logs. The 1 ms diagnostic threshold can itself affect
throughput. The harness keeps original timing modes, tracks failed deadlock
trials and retains raw timings. Compare variants within each worker count.

## Experimental single-worker measurements

PostgreSQL 18.7 single-user mode. Seven rotations of the seven variants,
five discarded warmups and 40 timed transactions per scenario per trial.
Each table row pools 280 transactions. Rate is median trial titles/s ±
population standard deviation. Delta compares median rates to the same
scenario's parent. Duplicates measure attempted titles only. Negative
changes beyond 10% miss the gate. No lock-wait or deadlock measurements
are available in single-user mode.

| Page | Variant | Median / p95 ms | Titles/s ± SD | Delta |
| --- | --- | ---: | ---: | ---: |
| ordinary | base | 3.827 / 4.391 | 5,156.0 ± 127.8 | +0.00% |
| ordinary | global | 4.268 / 4.867 | 4,590.1 ± 75.8 | -10.98% |
| ordinary | deferred | 4.065 / 4.612 | 4,864.0 ± 90.6 | -5.66% |
| ordinary | shard8 | 4.256 / 4.939 | 4,670.8 ± 150.6 | -9.41% |
| ordinary | shard16 | 4.298 / 4.935 | 4,590.9 ± 88.9 | -10.96% |
| ordinary | shard32 | 4.366 / 5.382 | 4,428.7 ± 183.9 | -14.11% |
| ordinary | shard64 | 4.284 / 4.771 | 4,646.5 ± 46.1 | -9.88% |
| large | base | 25.967 / 27.762 | 764.6 ± 9.9 | +0.00% |
| large | global | 26.832 / 28.374 | 736.4 ± 7.5 | -3.69% |
| large | deferred | 26.557 / 27.600 | 747.8 ± 3.5 | -2.20% |
| large | shard8 | 26.868 / 28.261 | 734.3 ± 6.5 | -3.97% |
| large | shard16 | 26.971 / 28.102 | 735.8 ± 8.0 | -3.76% |
| large | shard32 | 26.987 / 28.705 | 734.4 ± 4.8 | -3.95% |
| large | shard64 | 26.871 / 27.955 | 738.6 ± 5.7 | -3.40% |
| duplicate | base | 0.243 / 0.308 | 80,044.0 ± 2,077.2 | +0.00% |
| duplicate | global | 0.259 / 0.344 | 73,466.7 ± 2,488.2 | -8.22% |
| duplicate | deferred | 0.260 / 0.319 | 76,648.5 ± 3,583.4 | -4.24% |
| duplicate | shard8 | 0.255 / 0.351 | 75,070.9 ± 4,062.3 | -6.21% |
| duplicate | shard16 | 0.256 / 0.324 | 73,915.0 ± 3,555.4 | -7.66% |
| duplicate | shard32 | 0.252 / 0.331 | 75,959.7 ± 2,316.8 | -5.10% |
| duplicate | shard64 | 0.250 / 0.303 | 77,946.6 ± 2,130.4 | -2.62% |
| prefiltered | base | 0.152 / 0.299 | 125,441.8 ± 20,772.9 | +0.00% |
| prefiltered | global | 0.146 / 0.177 | 132,804.7 ± 3,630.4 | +5.87% |
| prefiltered | deferred | 0.147 / 0.221 | 133,603.2 ± 14,033.2 | +6.51% |
| prefiltered | shard8 | 0.148 / 0.181 | 131,333.6 ± 4,417.7 | +4.70% |
| prefiltered | shard16 | 0.146 / 0.201 | 135,082.3 ± 10,555.9 | +7.69% |
| prefiltered | shard32 | 0.147 / 0.198 | 128,802.9 ± 6,901.2 | +2.68% |
| prefiltered | shard64 | 0.146 / 0.177 | 135,941.5 ± 5,179.9 | +8.37% |

The backend timed the epoch and three global counters in one SQL statement
after writes, with 10 warmups and 200 samples per trial. These 1,400 reads
per variant exclude client I/O, concurrent writes and per-user lookups.
The untracked parent has no comparable query.

| Variant | Snapshot median / p95 µs |
| --- | ---: |
| global | 10.000 / 11.000 |
| deferred | 11.000 / 14.000 |
| shard8 | 34.000 / 46.000 |
| shard16 | 36.000 / 49.000 |
| shard32 | 43.000 / 56.000 |
| shard64 | 59.000 / 77.050 |

## Alternatives and correctness

All experiments retain transition-table classification, null-safe no-op
detection, direct SQL and FK cascade behavior. They leave per-user preference
updates, incarnation UUIDs, the epoch, the lease fence and checkpoint in the
original transaction. The prototypes substitute the counter fragment only
in SQL rendered for private test clusters. They do not install migrations.

| Property | A. Deferred reduction | B. Shard sum | C. Transactional journal |
| --- | --- | --- | --- |
| Write path | Insert a unique pending marker per transaction and source. A deferred constraint trigger advances all dirty sources in sorted order and deletes the markers. | Atomically increment a source shard on each qualifying statement. | Insert immutable events for actual transition changes. A reducer claims committed events in batches. |
| Rollback and visibility | Marker and reduction roll back with data. Other snapshots see both changes together. | Delta and data commit or abort together. | Events roll back with writes. Aggregator must move deltas and retire exactly its claimed rows in one transaction. |
| Commit ordering | The short final UPDATE serializes competing committers. No reliance on transaction start order. | Collisions serialize within a shard. Disjoint shards commit independently. | Process visible events regardless of ID order. A late lower ID must still be eligible. |
| Read overhead | Same three rows and epoch. Within the writing transaction global counts lag until constraints flush. | Aggregate all shards for every requested source at one snapshot. | A strict reader needs the compacted total plus every still-visible pending delta in the same snapshot. Reading only the compacted total gives eventual consistency. |
| Contention and deadlocks | Counters remain hot during commit. Marker index, extra WAL and vacuum. Immediate constraint mode brings the locks forward again. | Same-shard collisions still hold locks for the page. More rows increase inspection work. | Writers avoid a shared counter. Reducers can collide on summaries or claimed rows. Queue backlog, cleanup, recovery and monitoring required. |
| Future cache and model compatibility | Committed snapshots retain the existing interface. Never publish from uncommitted writes. | View or one aggregate query exposes the same logical interface. | Only a strict aggregate or a proven publication barrier is eligible for cache identity. |

**A is the first candidate to validate.** It had the lowest ordinary and
large-credit median times among tracking variants and kept reads inexpensive.
A page with six nonempty inserts advances each media source once under
default deferral. Global and sharded versions advance each six times. Both
duplicate cases advance neither. This changes counter granularity. Consumers
must compare tokens rather than infer event counts. A deferred commit failure
must propagate through the transaction context. SET CONSTRAINTS IMMEDIATE
can flush early or more than once. The pending table is a regular logged
table. Its index and vacuum cost need longer mixed-load trials. Prevent
application DML on pending rows outside the tracking functions in production.
A user preference lock may now precede global locks. Validate interactions
with mixed writes, cascades and early constraint flushing. Sorted source
order within a flush cannot guarantee transaction-wide deadlock freedom.

**B is the fallback candidate.** The prototype keeps a fixed base per source
and N zero-initialized deltas. It selects one shard per transaction using
the full transaction ID modulo N. This ID is only a routing input. Real
allocation patterns can cluster. Under an illustrative independent uniform
assignment, four writers have about 59%, 33%, 18% and 9% probability of at
least one collision for 8, 16, 32 and 64 shards respectively. These are
neither measured wait probabilities nor a guarantee about PostgreSQL XIDs.

For a fixed epoch and source, let G(S) be the base plus SUM of all N deltas
visible to snapshot S. The prototype requires exactly N unique in-range
shards or omits that source so inspection fails closed. Each committed
qualifying statement adds one to precisely one delta. Atomic UPDATE prevents
lost additions on a collision, or the transaction must abort and retry.
A rolled-back addition contributes zero. For successive committed snapshots
on the same primary with nested visible commit sets, G(S2) minus G(S1)
is exactly the number of newly visible qualifying statements. If B commits
before earlier-started A, the sum first includes B and later includes both.
A single SELECT for all sources and the epoch avoids mixed snapshots. Use
the same repeatable-read snapshot for data extraction. Older pinned snapshots
can correctly read older values. No ordering guarantee extends across restores,
replica lag, counter resets or shard-set changes. Forbid manual resets, check
overflow and change epochs on discontinuities.

**C was evaluated without implementation.** A transactional reducer can
claim rows with FOR UPDATE SKIP LOCKED, add per-source sums and delete only
the claimed rows in one commit. A reader sees either the old total and
those pending events or the new total without them. A failed reducer leaves
the events available for retry. Sequence maxima, highest event IDs and
transaction IDs cannot certify that all lower numbers have committed.
For Reckond this adds a worker and backlog-sensitive reads without a proven
need. Neither A nor B requires an external coordinator.

## Reproduction and rollout gate

Run from backend with a non-root account and PostgreSQL binaries on PATH.
The benchmark accepts no database URL. Output paths use exclusive creation.

```bash
source .venv/bin/activate
OUT=$(mktemp -d)
echo "$OUT"
python tests/diagnose_generation_locks.py
python -m pytest -q -s tests/test_generation_prototypes.py
python -m pytest -q tests
for workers in 1 2 4; do
  python tests/benchmark_generation_prototypes.py --workers "$workers" \
    --trials 7 --pages 40 --output "$OUT/workers-$workers.jsonl"
done
```

Each JSON line contains one variant and trial with page latencies, elapsed
time, throughput, verified increments, lock observations and global snapshot
timings where applicable. The 1-worker sandbox raw output and lock log are
local ignored files under `benchmark-results/phase621-single.jsonl` and
`benchmark-results/phase621-locks.log`. Original evidence is preserved above
and the previous benchmark and Phase 6.2 documentation remain unchanged.

Before approval verify reverse commits with pinned readers, same-shard
collisions, trigger classification, rollback, account identity and actual
worker rejection of stale checkpoints. Run mixed rating, cascade and import
loads and repeat with the real worker implementation. Measure waits, p95,
lease margin, statement failures, deadlocks and storage churn. Require
the throughput gate for every worker count, no lost changes, no unexplained
deadlocks and a green full suite. The earlier 164-test local pass predates
these experiments.

After review, prefer an additive successor to `ece1d237e01d` if it has
been applied or shared anywhere. Quiesce writers, preserve existing totals,
epoch and user state and switch trigger functions transactionally. For A,
create the marker table and deferred trigger first. For B, seed zero deltas
against the current totals and protect the reader contract. Test downgrade
with writers stopped, draining markers or folding all deltas back into
global counters atomically. Do not reset generations. If preserving continuity
is impossible, rotate the epoch before allowing any derived state to be used.
No migration is authorized by this evaluation.

### Sandbox verification

The complete suite reported **127 passed, 7 failed, 47 setup errors**.
All 54 unsuccessful cases encountered PostgreSQL's Unix socket bind denial.
The 10 new socket-free tests passed. The seven prototype tests requiring
independent connections failed during server startup before exercising
their assertions. The run used a temporary selector polling workaround
outside the repository for sandbox asyncio wakeups. Both 2- and 4-worker
benchmark attempts also stopped at startup. Concurrent rates, p95, measured
wait durations, blocker PIDs, deadlocks and reverse-commit assertions are
outstanding. The single-worker samples cannot establish concurrent acceptance.

## Phase 6.2.3 — Targeted overhead investigation

**Decision pending review.** Keep deferred tracking and the original gate. Three
controlled cells exceed a 10% throughput loss. No trials were removed, no
production code changed and no migration was applied to a live database.
The earlier sandbox status above is historical. The supplied local suite
result was 186 passing tests.

### Historical data audit

Under `backend/benchmark-results`, 13 JSONL files contain 385 records.
`tests/analyze_generation.py` reads all variants, including shards, checks
seven complete rotating trials per file, 40 measured pages per worker per
scenario, and rate times elapsed against 20 titles per page. It prints
per-trial paired changes, dispersion, latency, waits and worker budgets.
Historical inputs were left intact. These are the original changes in median
rate versus the same file's baseline, in percent. Each triplet follows
worker order 1 / 2 / 4. Braces denote separate files.

| File or directory | Compared variant | Ordinary | Forced duplicate |
|---|---|---|---|
| phase621-single.jsonl | deferred prototype | −5.66 | −4.24 |
| phase621-workers-{1,2,4}.jsonl | deferred prototype | −8.23 / −10.10 / −1.14 | +0.77 / −24.78 / −5.99 |
| phase622-workers-1.jsonl | final | −21.27 | −7.22 |
| phase622-final-workers-1.jsonl | final | −11.93 | −2.56 |
| phase622-isolated-workers-1.jsonl | final | −8.58 | −2.88 |
| phase622-repeat-REIieu/workers-{1,2,4}.jsonl | final | −22.85 / −10.87 / −3.75 | −12.94 / −17.46 / −7.90 |
| phase622-controlled-8HRX4Q/workers-{1,2,4}.jsonl | final | −9.42 / **−12.46** / −2.22 | −7.06 / **−20.64** / **−28.64** |

Controlled large metadata reproduced −2.93 / −4.79 / −3.36 and prefiltered
−2.74 / +19.64 / +18.03. Four-worker ordinary reproduced 14,203.3 baseline,
2,150.6 global and 13,888 final titles/s. Logged waits fell from 3,063
global to 21 final there. No concurrent deadlocks were recorded. One-worker
runs have no wait instrumentation. File labels identify variants, but the
records lack source hashes, host load and storage telemetry.

The gate uses the ratio of two medians. Pairing by trial is a sensitivity
check only. Final runs rotate base/global/final, global/final/base,
final/base/global and repeat, ending with the first order. Thus final ran
last three times and first and second twice each. Phase 6.2.1 rotated seven
variants through all positions. The controlled paired changes follow in
trial order, with population SD of rates in titles/s.

| Case | Paired changes (%) | Median pair | SD base / final |
|---|---|---:|---:|
| Ordinary 2 | −17.6, −14.6, −12.0, −14.1, −7.9, −12.2, −13.8 | −13.76% | 246 / 239 |
| Duplicate 2 | −53.7, −31.7, −26.9, +27.5, +32.2, −29.5, −12.2 | −26.92% | 18,292 / 16,547 |
| Duplicate 4 | +23.0, −24.9, +22.3, −52.0, −0.5, −31.3, −28.6 | −24.94% | 23,562 / 46,316 |

Ordinary lost in all positions and breached in six pairs. Repeat paired
median was −10.38%, prototype −9.72%. Duplicate signs flip even with
identical order (trials 1 and 4). Four-worker repeat duplicate passed the
original gate while its paired median was −11.30%. Even checkpoint-only
four-worker prefiltered changes from +18.03% to −9.47% under pairing.
Seven short trials cannot separate order effects from system variability.

### What elapsed time measures

Every variant initializes a fresh cluster. SQL generation, server startup,
connection creation, five warmups per worker, barrier waiting, shutdown and
validation are outside the timer. The concurrent interval spans earliest
post-barrier start to latest finish. Each page includes client execution,
implicit transaction start, fenced checkpoint and commit. Start skew,
scheduling within calls and loop gaps can affect elapsed. One worker uses
server clock probes in single-user mode and sums page intervals. It cannot
isolate the cost of adding a second worker.

All variants share the generator, fixed scenario order and disjoint worker
IDs. Ordinary inserts 20 titles, details, genre and keyword links plus 100
cast and 100 crew rows. Large uses 1,000 of each credit type. Duplicate
replays only the first 20 ordinary title IDs, then checkpoints. Prefiltered
only checkpoints. These rates count attempted titles. The harness verifies
title totals and each worker version, expected counters and final marker
drain. Both productive cases advance catalog and content once per page in
final, zero for duplicates and prefiltered. The stored increments field is
an expectation backed by aggregate checks, not a per-page trace. These are
synthetic SQL pages, excluding application fetching and preprocessing.

Reconstruct each worker by splitting the ordered latency vector into
40-page blocks. For each trial, wall = average worker sum + (longest sum
minus average) + (wall minus longest sum). Below are **arithmetic means**
over seven trials in ms so the parts add, subject to rounding. The last
term bounds the impact of gaps on the longest summed worker's timeline.
It cannot identify scheduling delays inside database calls.

| Case | Wall base → final | Average worker | Imbalance | Remainder |
|---|---:|---:|---:|---:|
| Ordinary 2 | 174.33 → 200.88 | 172.73 → 198.86 | 1.34 → 1.77 | 0.26 → 0.25 |
| Duplicate 2 | 17.58 → 21.50 | 15.64 → 19.61 | 1.80 → 1.72 | 0.13 → 0.17 |
| Duplicate 4 | 20.09 → 25.30 | 17.38 → 20.01 | 2.57 → 5.11 | 0.14 → 0.17 |

* Ordinary 2 has a persistent in-page cost. Pooled median rose 4.212 →
  4.650 ms and mean 4.318 → 4.971 ms. Each final trial recorded one wait
  (acquisition durations 4.693–8.007 ms, median 7.372), versus none at
  baseline. In five trials both workers exceeded 8 ms on measured page
  38. The logs in JSON lack page association and lock identity. Even
  charging the entire observed acquisition to elapsed cannot explain the
  typical 25 ms gap. Sub-millisecond waits escape the 1 ms logging threshold.
* Duplicate 2 pooled median rose 0.316 → 0.395 ms and mean 0.391 → 0.490.
  Most extra time is inside calls. At four workers median barely moved
  (0.396 → 0.403) but mean rose 0.434 → 0.500 and extra worker imbalance
  accounts for about half the mean wall increase. Median walls were 20.60
  and 28.86 ms. Trial 4 jumped from 15.5 to 32.2 ms. Neither duplicate
  group logged a lock wait. The slowest worker determines completion.
  Pooled medians discard this information. Scheduling, WAL sync/group
  commit, cache and client delays remain unassigned.

### Separate single-user diagnostics

PostgreSQL 18.7, Python 3.14.10, TMPDIR on the requested storage. Unix
socket bind returned EPERM. The following measurements use fresh disposable
clusters in base/final/final/base order, 20 warmups per block, 200 ordinary
and 2,000 duplicate measured transactions per run. Values are median µs,
including clock probe and standalone command overhead. BEGIN is outside
these component timings. No comparison here substitutes for the gate.

| Component | Base 1 | Final 1 | Final 2 | Base 2 |
|---|---:|---:|---:|---:|
| Ordinary execute | 3807.5 | 4141.5 | 4121 | 3932.5 |
| Ordinary commit | 937 | 1167.5 | 1061 | 960 |
| Duplicate execute | 281 | 641 | 259.5 | 245 |
| Duplicate commit | 683 | 843 | 594 | 671 |

In 1,000 isolated transactions per final run the empty probe took 21/22
µs, first two-source pending insert 92/101.5, repeated conflict 68/69,
forcing both deferred events via SET CONSTRAINTS 144/158, and subsequent
commit 645/679. Two standalone generation updates took 137.5/308.5 µs.
These separately parsed statements overlap in purpose. Do not add them
or subtract them to estimate nested PL/pgSQL time. Six productive statements
attempt the same pair of markers, five encountering conflicts. The first
deferred event drains and updates both sources in order, the second finds
nothing. Both execution and commit show plausible costs, with a noisy
storage component. Concurrent commit share remains unknown.

EXPLAIN ANALYZE reported 20 conflicts, zero inserted and one rec_insert
call in all 520 probes per final run. First calls took 545/549 µs in fresh
backends, warm medians **8 µs** each over 500 probes. The transition table
is empty, so rec_media returns without inserting markers or scheduling a
flush. Warm trigger body time alone is small relative to the concurrent
mean gaps (99/66 µs). EXPLAIN excludes some statement machinery from the
trigger line and this is a different environment. The anomalous 641 µs
duplicate execute median is retained. There is no basis for assigning
the full duplicate loss to generation updates or for dismissing it as noise.

### Review plan and local reproduction

1. Run the separate parallel profiler first on a quiet host and record
   storage, CPU load and PostgreSQL settings. Eight counterbalanced pairs
   measure 400 ordinary and 4,000 duplicate pages per worker after five
   warmups each. Large and prefiltered are omitted, changing cache history.
   Compare worker start skew, per-worker totals and commit tails. Each
   sample is [start relative to worker start, execute, commit] in ms.
   Add epoch_offset to worker start in seconds to align with PID-tagged
   log timestamps. Exclude warmup log entries. Check whether the ordinary
   spike follows page count, a lock or a WAL flush. Collect OS scheduling
   and disk latency alongside a repeat if attribution remains unclear.
2. If ordinary execution dominates, compare marker conflict handling in
   disposable schemas against an existence guard, accounting for extra
   lookups and preserving the unique constraint. If commits dominate,
   profile drain and second empty event separately before considering a
   reduction in deferred work. Require rollback, savepoint, immediate
   constraint, reverse-commit and fencing coverage. Retain the architecture.
3. If duplicate execution still regresses, compare matched disposable final
   fixtures with the entertainment insert trigger enabled versus disabled
   **only for verified zero-row statements**. Separate transition capture
   from function time with a no-op trigger control. No production bypass
   is proposed. If scheduling or storage explains the difference, report
   it separately and repeat the original gate. No threshold change.

Use a non-root account with matching PostgreSQL server and client binaries
on PATH. The backend environment was audited against pip freeze. Runtime
and migrations use requirements.txt including Alembic and its template
dependencies. Generation benchmarks use those pins and the standard
library. requirements-dev.txt includes them plus pytest and pytest-asyncio.
No existing pins changed. Use a fresh virtual environment if needed.

```bash
cd /home/neeraj/Storage/Unified_entertainment_platform/backend
export TMPDIR=/home/neeraj/Storage/pg-tmp
mkdir -p "$TMPDIR"
# For a new environment run python3.14 -m venv .venv first
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pip check
postgres --version
python tests/analyze_generation.py
python -m pytest -q tests/test_cast_migrations.py tests/test_generation_migrations.py
out=$(mktemp -d benchmark-results/phase623-XXXXXX)
python tests/profile_generation.py > "$out/components.txt"

# Requires local Unix socket support
python -m pytest -q tests
for w in 2 4; do
  python tests/profile_generation_parallel.py "$w" "$out/profile-$w.jsonl"
done

# Original acceptance runs, independent of profiling
for w in 1 2 4; do
  python tests/benchmark_generation_prototypes.py --workers "$w" --pages 40 \
    --trials 7 --variants base global final --output "$out/gate-$w.jsonl"
done
python tests/report_generation_benchmark.py "$out"/gate-*.jsonl
```

Use the explicit tests path. Unscoped pytest also collects an application
script that opens the configured database during import and failed here.
The session fixture and both benchmark drivers use temporary data roots
under TMPDIR. The single-user fixture registers immediate per-test cleanup.
Long or shell-sensitive paths use a private short socket directory under
/tmp only for socket files. Set TEST_PG_SOCKET_DIR to an existing short
absolute directory to override it. Servers stop before directory cleanup.
Use a new output directory per run. In this sandbox 186 tests collected,
13 socket-free migration tests passed, and the long-path fallback and
cleanup check passed. Concurrent profiling and the full local rerun are
outstanding due to socket restrictions.
