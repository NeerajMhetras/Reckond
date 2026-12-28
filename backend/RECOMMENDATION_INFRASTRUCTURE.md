# Reckond recommendation infrastructure

**Phase 6 complete.** Phases 6.6 and 6.7 are closed following the full local
regression pass. The accepted Phase 6.2 and 6.6 performance exceptions
remain deferred to Phase 10 with the original targets unchanged.

## Phase 7.2 interaction operations

The new Alembic head is `c72e4950d138`. The Phase 6 migration examples below
are historical and stop at `b642df19a702`. Apply the new additive revision
through the normal reviewed deployment process before deploying interaction
routes, then deploy the client. There is no opt-in backfill. Restrict writes
to trusted roles. A code rollback can leave these tables intact. Downgrading
drops consent, all passive history and explicit feedback. Never downgrade a
populated environment for validation.

See [collection and privacy semantics](PERSONALIZATION_ARCHITECTURE.md#3-implemented-storage-attribution-and-privacy-contract).
Keep request bodies, Authorization and X-Recommendation-Proof out of logs and
shared HTTP caches. Forward the custom attribution headers. Enforce TLS,
trusted origins and ingress rate/body limits. Neither proof issuance nor
event storage changes v2 cache identity, scoring, eligibility or model versions.
Do not flush Redis. Before reopening a restored database, rotate the tracking
epoch as in the Phase 6 restore procedure, reconcile erasures and withdrawals,
and remove expired records. Never infer consent from a login or a rating.

### Local verification

From the repository root with PostgreSQL tools, Redis or Valkey and the
development environment installed, run as a non-root user. Offline SQL
rendering does not connect to the configured database. The migration test
uses private PostgreSQL single-user mode for upgrade, rollback, downgrade
and reinstallation. The concurrency fixture independently upgrades a fresh
private cluster to head and clones its database for testing.

```bash
cd backend
source .venv/bin/activate
export TMPDIR=/home/neeraj/Storage/pg-tmp
mkdir -p "$TMPDIR"
unset PGHOSTADDR PGSERVICE RECOMMENDATION_STATUS_DIR
python -m alembic heads
python -m alembic upgrade b642df19a702:c72e4950d138 --sql
python -m pytest -q -rs tests/test_interaction_migration.py tests/test_interactions.py tests/test_offline_baseline.py
python -m pytest -q -rs tests
cd ../frontend/entertainment-system
node tests/observations.test.mjs
npm run lint
npm run build
```

Require the socket-backed tests to pass locally. Also check a private test
account in a browser. Verify default off, enable, wait for visible cards,
open a title, inspect only that account's history, disable and erase.
Confirm that feedback survives erasure and another account has no access.
Avoid recording proofs or identifiers in test reports.

### Passive observation retention

Before enabling real collection, assign an operator to run the following
from the backend environment against the intended deployment at least daily.
Phase 10 should automate this with a host timer, monitor missed runs and
alert on persistent backlogs. There is no API background cleanup task.

```bash
python -m app.scripts.cleanup_interactions --batch-size 500 --batches 10
```

The job deletes only observations older than 90 days by server receipt time.
It uses the expiry index order and FOR UPDATE SKIP LOCKED. Each transaction
selects at most 2,000 victims and one invocation allows up to 100 batches.
Lock and statement timeouts are 2 and 10 seconds. Earlier batches survive a
later failure. Re-run after contention or errors. If the default run deletes
5,000 rows, schedule another bounded pass. A short batch may skip locked
rows. Check the oldest receipt with a restricted SQL role after maintenance.

```sql
SELECT min(received_at) AS oldest_observation FROM interaction_events;
```

The API history cutoff applies even if physical cleanup is delayed. Backup
expiry must be managed separately. User-requested erasure removes one owner's
entire passive history atomically. Cleanup never removes consent, feedback,
ratings, logs or saves.

## Phase 6.7 — operations runbook

### Health contracts

Keep the existing GET / check for compatibility. Use GET /health/live for
process liveness and GET /health/ready for core traffic routing. Neither
route schedules refresh work. Both return JSON without identities, versions,
connection details or exception text.

| Situation | Live | Ready | Recommendation behavior |
|---|---|---|---|
| PostgreSQL and both models current | 200 | 200 | Hybrid available for rated accounts |
| Redis unreachable | 200 | 200 if PostgreSQL responds | `redis=false`, compute eligible responses without cache |
| Either model missing, empty, stale, ahead or from another epoch | 200 | 200 if PostgreSQL responds | `models_ready=false`, `recommendations=degraded` |
| PostgreSQL query fails or probe exceeds deadline | 200 | 503 | `ready=false`, `recommendations=unavailable` |
| Core SELECT succeeds but tracking state cannot be read | 200 | 200 | `recommendations=unavailable`, investigate tracking |

Liveness uses no dependency calls. Readiness runs one Redis PING and a
PostgreSQL probe concurrently outside the event loop. The latter uses SELECT 1
and a fixed-size generation query with a 750 ms local statement timeout.
Each dependency has a one-second caller wait budget and at most one probe in
flight per worker. Repeated checks share unfinished work. A timeout cannot
kill a blocked driver thread. Sessions close when the call returns. Configure
network and driver timeouts for the deployment. Pool checkout pressure can
also cause 503. Readiness is a sample of this worker. It cannot guarantee
the next request or validate every database permission. Cold-start popularity
remains distinct from degraded fallback. A Redis outage alone leaves the
hybrid readiness indicator unchanged.

### Local inspection and launch

There is no application administrator role. Detailed diagnostics are local
only. Run as the service account in the backend directory. Set a private,
absolute runtime directory before launching the API to enable snapshots.
Use the same setting in the inspection shell.

```bash
cd backend
source .venv/bin/activate
export RECOMMENDATION_STATUS_DIR="$(mktemp -d)"
printf '%s\n' "$RECOMMENDATION_STATUS_DIR"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

In a second shell, set RECOMMENDATION_STATUS_DIR to the printed path.
The first CLI queries authoritative PostgreSQL state in a read-only
repeatable-read transaction. The second reads each worker's last file.
It starts no models and makes no claim that a PID is still live.

```bash
cd backend
source .venv/bin/activate
read -r -p 'Private runtime directory: ' RECOMMENDATION_STATUS_DIR
export RECOMMENDATION_STATUS_DIR
curl -fsS http://127.0.0.1:8000/health/live
curl -sS -i http://127.0.0.1:8000/health/ready
python -m app.scripts.recommendation_generations
for f in "$RECOMMENDATION_STATUS_DIR"/recommendation-*.json; do
  [ -f "$f" ] || continue
  pid=${f##*-}
  python -m app.scripts.recommendation_status "${pid%.json}"
done
```

Snapshots are disabled by default. The service rejects a configured
directory without owner-only 0700 permissions, a relative path, a symlink
or a different owner. Use a trusted parent. Each worker atomically replaces
a 0600 file roughly every five seconds and removes it on graceful shutdown.
Check `sampled_at` and PID against the process supervisor. A crash can leave
a stale file. A write outage logs a warning. Use a local filesystem.

Compare the CLI epoch and source generations with each worker's
`models.content` and `models.collaborative`. Desired values follow the last
poll or build validation. Compare published versions only within the same
epoch. Check lag, freshness, active and pending flags, failures, error
category, retry time, last duration and dimensions. Content dimensions count
titles. Collaborative dimensions count users, rated items and ratings.
Poll and scheduling timestamps are monotonic seconds relative to the file's
`monotonic` sample. Build history in `metrics.builds` uses UTC timestamps
and seconds. It retains the most recent start, finish, successful publication,
failure and rejection when present. A successful build may be rejected at
publication. Diagnostic sections can straddle a concurrent publication.
Resample before treating a transient discrepancy as a fault.

`metrics.counts` counts authenticated handler entries, completed responses,
lookup outcomes, bypasses, write failures, degraded model fallback,
builds and publications. Missing counters mean zero. A miss can also record
a write failure. No user labels or request histories are retained. Metrics
reset on process restart and have no cross-worker aggregation.

Configure Python logging for the `app` namespace at INFO and retain
LogRecord fields such as `process`, `kind`, `desired`, `published`, `generation`,
`duration`, `error` and `retry_seconds`. Plain message-only handlers omit
extra fields. Look for application lifecycle events, `model_target_observed`
(initial or coalesced), build start and finish, `model_published`,
`model_publication_rejected`, poll and build failures and recovery.
Repeated retries and per-request cache diagnostics use DEBUG. Dependency
and recommendation transitions are rate limited per component and direction
to one per minute. Inspect counters during rapid flapping. Avoid SQL echo,
request headers and credential-bearing configuration dumps.

### Configuration and deployment

See `.env.example` for the environment names. Supply actual credentials
through private settings. Times are seconds. Nested refresh variables
use the `RECOMMENDATION_REFRESH__` prefix.

| Setting | Default | Constraints and meaning |
|---|---:|---|
| POLL_SECONDS | 5 | Positive finite delay after successful polling |
| CONTENT_DEBOUNCE / CONTENT_MAX_DELAY | 10 / 60 | Nonnegative debounce ≤ positive maximum |
| COLLABORATIVE_DEBOUNCE / COLLABORATIVE_MAX_DELAY | 2 / 5 | Same rule, separate batch |
| RETRY_INITIAL / RETRY_MAX | 5 / 300 | Positive finite initial ≤ maximum, exponential with jitter |
| REDIS_CONNECT_TIMEOUT / REDIS_SOCKET_TIMEOUT | 0.2 / 0.2 | Each positive and ≤30, zero client retries |
| RECOMMENDATION_CACHE_TTL | 300 | Integer 1–2147483647, retention only |
| DB_POOL_SIZE / DB_MAX_OVERFLOW | 5 / 10 | Integer 1–1000 and 0–1000 per PostgreSQL application engine |
| DB_POOL_TIMEOUT | 30 | Pool checkout wait, positive and ≤600 |
| Uvicorn --workers | Specify 1 initially | Positive process count, controlled by launcher |

Maximum batch delays bound scheduling after observation. Polling, active
builds, retries and construction add latency. REDIS_URL takes precedence
over VALKEY_URL. Explicit timeout settings override URL timeout parameters.
Pool settings retain SQLAlchemy's previous PostgreSQL defaults. Count up to
15 checked-out connections per API worker with those defaults and budget
separately for ingestion, other applications, administration and migrations.

Begin with one worker on memory-constrained hosts. Phase 6.6 measured about
352 MiB initial and 567 MiB peak RSS in the first worker. The sampled
two-worker load reached about 863 MiB aggregate RSS and 786 MiB PSS.
Each process independently polls, builds, retains old and new models during
replacement and owns a pool. Simultaneous builds and rolling restarts can
increase peak usage. Reserve additional memory for PostgreSQL, Redis,
ingestion, the OS and headroom. These samples provide no production limit.

### Failure recovery

1. **PostgreSQL.** Check readiness, `model_poll_failed`, the generation
   CLI, server availability, network, role permissions and pool utilization.
   Database-backed requests may fail even with a warm cache because a fresh
   snapshot is required. Restore connectivity. Polling retries automatically.
   Verify 200 readiness, a successful CLI read, `model_poll_recovered` and
   convergence of both sources in every worker. If tracking alone fails,
   check schema and triggers before routing recommendation traffic.
2. **Redis.** Inspect the readiness Redis flag, read/write failure counters
   and the cache service's access policy. PING does not certify write access.
   Restore connectivity and verify recovery on eligible traffic with the
   X-Recommendation-Cache header. A miss can repopulate an entry. Expect a
   subsequent hit on the same eligible identity. Generation changes make
   obsolete entries unreachable and TTL expires them. No flush is needed.
3. **Construction.** Compare desired and published versions, last failure,
   retry deadline, duration, dimensions and available memory. Prior valid
   models remain owned until replaced, subject to freshness checks. Stale
   rated requests bypass cache and use popularity. Resolve the dependency
   or input problem, allow backoff to run, then verify a new publication,
   zero consecutive failures and current matching versions. Empty inputs
   can legitimately keep hybrid unavailable. Health checks never force builds.
4. **Restore or clone.** Keep traffic and writers stopped. Confirm the
   intended destination and isolate Redis from other environments. Follow
   [the maintenance procedure](#maintenance-restore-and-rollback) to rotate
   the tracking epoch **before any restored instance serves requests**.
   Verify a different UUID, all three counters, trigger and pending queue
   integrity and `python -m app.scripts.recommendation_generations --verify-accounts`
   returning zero errors. This explicit maintenance scan replaces the old
   per-account CLI option. Account revisions must exist, be unique and nonzero.
   Epoch rotation does not revoke signed tokens. Use separate signing secrets
   for clones and invalidate prior sessions if restoring obsolete identities.
   Restart all API processes from empty model state and verify the new epoch
   and eventual convergence before reopening traffic.
5. **Deploy or restart.** Roll out authentication and recommendation consumers
   together. Require fresh login for legacy tokens lacking account revision.
   Drain traffic and send SIGTERM. Allow running builds and database calls
   to finish. Shutdown fences late publication, joins refresh workers and
   releases models. On startup expect core readiness before hybrid readiness.
   Verify each PID independently. A healthy worker can share compatible cached
   responses while a lagging worker bypasses them.

### Local regression procedure

Use a non-root shell with the existing backend environment, PostgreSQL server
tools and either Redis or Valkey installed. These tests own their fixtures.
Run from the repository root and retain the final pytest totals and skip reasons.

```bash
cd backend
source .venv/bin/activate
export TMPDIR=/home/neeraj/Storage/pg-tmp
mkdir -p "$TMPDIR"
unset PGHOSTADDR PGSERVICE RECOMMENDATION_STATUS_DIR
python -m pytest -q -rs tests/test_recommendation_operations.py
python -m pytest -q -rs tests
```

Any socket-related skip leaves the associated service checks unverified.
No additional reference benchmark or migration is required for this phase.

The Phase 6.7 sandbox selection passed 203 tests including all 14 new
operational cases. Three tests skipped because Unix sockets were unavailable.
The 63 PostgreSQL cases previously blocked by sandbox socket permissions
were deselected. The sandbox-only runner capped asyncio selector waits at
5 ms. These results do not verify the complete local regression suite.

### Phase 6 acceptance checklist

- [x] Architecture, transactional tracking, model ownership, refresh and
  generation-aware cache implementations are in place.
- [x] Local Phase 6.6 smoke and reference reports verified with zero reported
  violations and nine of eleven reference performance targets met.
- [x] Health, private diagnostics, bounded counters, configuration validation
  and the recovery runbook implemented.
- [x] Full local regression validation passed. The project owner confirmed
  **269/269 tests passed** with `python -m pytest -q -rs tests`.
- [x] Phase 6.6 closed with correctness accepted and two performance
  exceptions deferred to Phase 10.
- [x] Phase 6.7 closed with all 14 operational tests included in the full pass.

### Consolidated Phase 10 work

Preserve the 10% ingestion criterion and accepted Phase 6.2 exceptions for
two-worker ordinary ingestion (−12.46%) and forced duplicates with two
(−20.64%) and four workers (−28.64%). The Phase 6.6 exceptions are deferred
to Phase 10 with their original budgets intact. Direct Redis hit p95 was
11.96 ms against 5 ms and lightweight endpoint p95 was 116.43 ms against
100 ms. Review single-worker concurrency degradation, replacement latency,
larger collaborative datasets, long-run memory and multi-worker capacity
during production planning. No production sizing guarantee follows from
the bounded validation.

## Phase 6.6 — end-to-end validation

**9 of 11 performance targets passed. Both local benchmarks reported zero
correctness violations. Correctness accepted after the full local regression pass.** The original reports are in
`benchmark-results/phase66-20261224T172654Z/`. The smoke report recorded 92
HTTP observations with zero errors, eight confirmed direct Redis hits and
eight shared hits across two workers. Both workers published ratings
generation 19. Smoke used accelerated timers and 32 titles. All 11 smoke performance
checks were intentionally unscored.

The reference report recorded 1,024 HTTP observations with zero errors and
10,087 initial titles. The uncached hybrid service pass used 100 observations,
a user with 50 ratings and ten results. The collaborative dataset contained
only 865 ratings from 24 users on 352 items. Eight accounts exercised HTTP.
These measurements cannot establish performance at higher ratings density.

| Reference measure | Observed | Original target | Result |
|---|---:|---:|---|
| Warm computation p50 | 128.30 ms | ≤167.35 ms | Pass |
| Warm computation p95 | 198.88 ms | ≤250 ms | Pass |
| Warm computation p99 | 211.63 ms | ≤350 ms | Pass |
| Content construction median | 5.95 s | ≤8 s | Pass |
| Direct Redis hit p95, including validated decode | 11.96 ms | ≤5 ms | **Fail** |
| Initial RSS after model readiness | 351.88 MiB | ≤500 MiB | Pass |
| Peak process RSS | 566.88 MiB | ≤650 MiB | Pass |
| Lightweight GET / p95 during fit and traffic | 116.43 ms | ≤100 ms | **Fail** |
| Isolated collaborative refresh p95 | 6.40 s | ≤10 s | Pass |
| Isolated content refresh p95 | 19.96 s | ≤30 s | Pass |
| Sustained ingestion, first covering publication | 70.60 s | ≈90 s | Pass |

The three refresh targets are provisional. The warm computation budget applies
to service execution alone. HTTP timings also include authentication, snapshot
access, cache handling, response serialization and transport.

**Deferred Phase 10 technical debt.** Direct Redis hit p95 exceeded budget by
6.96 ms over 100 confirmed hits. The lightweight endpoint exceeded its p95
budget by 16.43 ms across 100 confirmed overlaps. Both targets remain failed.
The run does not isolate the cause of either miss.

### HTTP behavior

See the [full scenario table](BENCHMARKING.md#reference-http-results) for
latency percentiles, throughput and observed outcomes. Each of the three
priming passes had eight misses. The outage yielded 100 read failures,
recovery yielded 100 hits and paced writes produced 97 bypasses and 3 misses.

Same-user throughput on one worker fell from 43.54 to 33.20 requests/s
as concurrency rose from 1 to 8 despite 100 confirmed hits at each level.
HTTP p95 rose from 34.92 to 328.33 ms. Two workers served 91.43 requests/s
with 100 hits in the multi-account routing scenario. The comparable
single-worker multi-user run served 70.45 requests/s. During gated
replacement all 100 requests bypassed cache and p95 reached 841.80 ms.
The intentional pause limits extrapolation to routine refreshes. Mixed-write
throughput includes pacing. Redis read failures during the induced outage
still returned successful HTTP responses.

### Freshness, replacement and resource evidence

Five isolated rating commits, three isolated content commits and one
ten-commit rating burst each produced a bypass followed by a miss after
publication. The burst reached ratings generation 17 in 4.79 s from its last
commit. The isolated p95 values estimate degraded windows from commit to
publication. These small samples and one sustained run give provisional
results, with little evidence about rare delays.

During a deliberately paused build the first worker published content
generation 6 while the desired generation was 7, then published 7. Over 35 pages of 20 titles
and 35 rating changes, content advanced from 7 to 42 and ratings from 17
to 52. Writes spanned 69.11 s. The first covering content version, 39,
appeared after 70.60 s (4.03 s polling, 60.00 s batching, 6.57 s build).
Full convergence to 42 followed 16.26 s after the last page. The second
worker initialized at content 42 and ratings 52. Both reached ratings 53
after the final mutation in 5.64 s and 3.25 s respectively.

Both reports show at most one active and one outstanding build per kind
per worker. All tracked activity, including checked-out connections, returned
to zero and no retired model remained reachable through the tracked weak
references at the idle check. Reference connection peaks were 9 and 7.
The first worker reached 526.45 MiB RSS while old and candidate models
coexisted, peaked at 566.88 MiB overall and ended at 504.67 MiB. The sampled
two-worker load peak was 863.16 MiB RSS and 785.98 MiB PSS. Whole-process
samples about 50 ms apart can miss short spikes. RSS can double-count shared
pages. The overlap reading includes other allocations, and elevated final
RSS leaves long-run memory behavior unresolved.

### Regression evidence

The earlier Phase 6.6 regression run used the restricted sandbox. It recorded
189 passes, 11 failures, 52 setup errors and 3 skips. All 63 unsuccessful
cases reported PostgreSQL socket binding denials. The rerun excluding them
had 189 passes and 3 skips. The subsequent full local Phase 6.7 suite passed
269/269 tests, including the Phase 6.6 integration cases. This result
provides the regression evidence for closure. The original Phase 6.6
local test totals remain unconfirmed.

### Cross-component checks

The private Uvicorn workers have separate interpreters, lifespan managers,
pools and refresh loops. They share only the disposable database and cache
as application services. The test driver uses Unix sockets, a private
directory for barriers and atomic status snapshots, and signed
revision-bound access tokens. No application diagnostics route is added.

The mutation case uses the rating and log routes, production ingestion page
commit with synthetic provider data, a metadata edit during fitting, cache
restart, epoch rotation, account replacement and shutdown after the
publication fence. The two-worker case pauses a request after its old cache
miss. A rating commits and the current worker populates a new identity.
The stale worker must bypass that entry. It catches up while its old reader
still holds the retired model. The old reader then returns a distinguishable
result containing the newly rated item. Both processes must still hit the
new response excluding that item, including after one worker restarts.

A committed mutation changes cache eligibility for new snapshots immediately.
Rated users can receive degraded popularity until both models match.
Publication of an intermediate build can reduce lag while requests still
bypass. Check the final covering version as well as the first publication.
The two-process workload uses explicit routing on one host. It cannot
establish behavior behind a production load balancer, eliminate duplicate
cold misses or prove absence of slow leaks beyond this bounded run.

No production defect was demonstrated in the executable subset. Investigate
any local failure against its specific outcome, generation timeline and
resource data before proposing a change. Historical Phase 6.2 performance
exceptions remain accepted Phase 10 debt.

## Phase 6.5 — generation-aware recommendation caching

**Deployment change.** Deploy the authentication and recommendation code
together across all API processes. Require a fresh login for existing
sessions. Both access and refresh tokens now contain a signed
`account_revision` claim alongside the numeric subject. Tokens without
that claim return 401. Do not leave older API workers serving v1 during
cutover. No new migration is needed beyond `b642df19a702`.

### Snapshot and authentication

Login obtains the password hash and revision in the same joined query.
Refresh validates the signed subject and revision against the live account
and carries the same revision forward. Other authenticated routes check
both fields in their user query. For recommendations the synchronous
authentication dependency verifies the access token without checking out
a database connection. A decoded principal alone does not authorize a
cache read.

The synchronous route captures one immutable published state. The fresh
request session starts a dedicated PostgreSQL REPEATABLE READ, READ ONLY
transaction. Its first data statement reads the user, account revision,
preference generation, global generations, epoch and existence of ratings.
A missing user or revision mismatch returns 401 before Redis access. An
incomplete tracking installation fails closed. Numeric ID reuse cannot
turn the old credentials into credentials for the replacement account.

The GET runs inside this transaction. On a miss the same snapshot supplies
ratings, logs, popularity, candidate retrieval, metadata and response
materialization. The code validates the complete projection and encodes
the cache value before leaving the transaction. FastAPI receives detached
data. The connection returns to the pool before SETEX. This trades one
bounded Redis read while holding a connection for a single authoritative
snapshot without another transaction or re-keying. A cache hit still
requires PostgreSQL. No publication lock is held after model capture.

### Eligibility and key format

`app/recommendation/cache.py` defines the frozen identity. Keys are
`recommendations:v2:<sha256>` over sorted compact JSON with named fields,
integer counters, explicit nulls and canonical UUID strings. All keys
include schema version 2, algorithm version 1, epoch, user ID, account
revision, preference generation, catalog generation, ratings generation,
mode and limit. The HTTP limit remains 10. Increment the algorithm version
when changing recommendation semantics and the schema version for
incompatible wire changes.

| Mode | Additional dependencies | Cache behavior |
|---|---|---|
| Hybrid | Desired content generation and actual content and collaborative model generations | Read and publish only when both payloads are present and match their source generations and epoch |
| Genuine cold start | None. Content and both model fields are null | Users without ratings can reuse popularity across model rebuilds. Ratings affect popularity, catalog affects rendered titles and preferences affect seen items |
| Degraded popularity | Ineligible | Missing, empty, stale, future or wrong-epoch models for rated users bypass reads and writes, including startup or failed builds that leave no compatible publication |
| No hybrid candidates or incomplete retrieval | Ineligible for publication | A hybrid miss can fall back to popularity or omit unavailable titles. Never store that result as a successful hybrid response |

A failed rebuild can leave a compatible previous state in service. The
same eligibility checks apply. A request keeps its captured identity for
both operations. If generation 101 commits during scoring at 100, the
old request may finish and store under 100 only. Concurrent misses may
duplicate work. Compatible processes can share entries. A process with
stale models cannot read a current hybrid entry. Newer models are also
rejected relative to an older request snapshot.

Database triggers remain the only generation writers. Rating and log
services no longer delete keys. Direct SQL, cascades and committed imports
change reachability through the same counters. Rollbacks preserve the old
identity. No v1 reads, scans, bulk deletes or active eviction are needed.
Old entries expire naturally. The default `RECOMMENDATION_CACHE_TTL` of
300 seconds controls storage retention. Redis capacity must accommodate
multiple retired keys per user until expiry.

### Resilience and diagnostics

A key-bound SHA-256 checksum protects against accidental corruption and
misplaced values. It does not authenticate a malicious Redis writer.
Restrict Redis access to trusted services. Reads validate strict JSON types,
complete type-specific media details, finite scores, uniqueness and list
bounds. Invalid entries are recomputed and may be replaced. Redis failures
return the computed response. A failed GET skips SETEX for that request.
Connect and socket timeouts default to 200 ms each, with zero client retries.
These are per-operation settings, not a total deadline for DNS, pool waits,
multiple reads or request execution. Failed computations do not publish.

Structured DEBUG `recommendation_cache` logs include outcome, lookup outcome,
mode, both freshness labels and bypass reason, without user IDs, tokens,
keys or payloads. The response body is unchanged. The low-cardinality
`X-Recommendation-Cache` header reports `hit`, `miss`, `bypass`,
`invalid`, `read_failure` or `write_failure`. The HTTP benchmark counts
these per mode, treating missing or unrecognized headers as unknown.
The optional direct Redis probe derives an eligible v2 key from its own
state and snapshot and performs only reads. See [benchmarking](BENCHMARKING.md).

### Phase 6.5 validation

Use PostgreSQL server binaries as a non-root user. The Redis integration
test launches a disposable Redis or Valkey process with TCP disabled,
persistence disabled and a private Unix socket. It skips if the executable
or socket support is unavailable. Tests never require clearing a live cache.

```bash
cd /home/neeraj/Storage/Unified_entertainment_platform/backend
source .venv/bin/activate
export TMPDIR=/home/neeraj/Storage/pg-tmp
mkdir -p "$TMPDIR"
python -m pytest -q -rs tests/test_recommendation_cache.py
python -m pytest -q -rs tests/test_recommendation_cache.py tests/test_model_refresh.py \
  tests/test_model_lifecycle.py tests/test_content_projection.py \
  tests/test_recommendation_retrieval.py tests/test_benchmark.py
python -m pytest -q -rs tests
```

The sandbox run collected 248 tests. Of those, 184 passed, 11 failed
and 52 had setup errors. All 63 unsuccessful cases reported PostgreSQL
socket bind denial. The disposable Redis case skipped for the same
restriction. The tests used a process-only 5 ms selector polling cap for
sandbox asyncio wakeups. The 86 socket-independent focused cases passed.
In PostgreSQL single-user mode the generated lookup query observed a
committed rating, both counter advances and the transition out of cold
start. Concurrent PostgreSQL and real Redis verification remain local.

## Phase 6.4 — automatic background refresh

FastAPI owns one `RefreshCoordinator` in `app.state.recommendation_refresh`
and one `ModelManager` in `app.state.recommendation_models` per lifespan.
PostgreSQL is authoritative. Only the manager owns model payloads.
The coordinator keeps scheduling metadata and uses the existing manager
for generation reads, construction, publication and shutdown.

The Redis startup check still runs before serving, off the event loop.
Startup then launches the first generation poll without waiting for the
database or model construction. The first successful poll schedules both
missing slots immediately. A versioned empty catalog, empty vocabulary or
empty rating set counts as processed until its source advances. The
coordinator can recover from a database outage. Authentication, popularity
queries and generation validation still need a working database.

### Scheduling rules

Settings are seconds. Set these environment variables or add them to
`backend/.env` before starting each process. The double underscore selects
a field within `RECOMMENDATION_REFRESH`.

| Setting | Default |
|---|---:|
| `RECOMMENDATION_REFRESH__POLL_SECONDS` | 5 |
| `RECOMMENDATION_REFRESH__CONTENT_DEBOUNCE` | 10 |
| `RECOMMENDATION_REFRESH__CONTENT_MAX_DELAY` | 60 |
| `RECOMMENDATION_REFRESH__COLLABORATIVE_DEBOUNCE` | 2 |
| `RECOMMENDATION_REFRESH__COLLABORATIVE_MAX_DELAY` | 5 |
| `RECOMMENDATION_REFRESH__RETRY_INITIAL` | 5 |
| `RECOMMENDATION_REFRESH__RETRY_MAX` | 300 |

Intervals and retry limits must be finite and positive. Debounce can be
zero. The initial retry ceiling cannot exceed the maximum.

- A single serial poller reads the epoch and global counters in a short
  read-only transaction. The next interval starts after a successful read.
  Content depends on content_generation and collaborative on
  ratings_generation. Catalog-only and preference-only changes do not
  schedule either model.
- Each slot has one pending batch. On a newly observed version, the
  monotonic deadline is the earlier of last change plus debounce and
  first change plus maximum delay. Repeated observations of an unchanged
  generation do not reset the timer. Workers wake at their deadlines even
  between polls. Continuous changes cannot extend the original batch cap.
- These limits bound batching from observation, not time from commit to
  publication. Add polling delay, database and thread availability, any
  active build, construction and validation time, retries and scheduling
  overhead. A deadline that expires during another build is eligible as
  soon as that slot becomes free.
- Starting a build consumes the batch. Observations during construction
  form the next batch. Publication validation can also reveal a newer
  target before the next poll. For inputs at 100 with the database at 105,
  the manager can publish 100 and the coordinator retains a request for
  105. It skips the follow-up if construction already captured the latest
  desired generation. Same-epoch observations never move backwards.
- A poll observing a new epoch resets old batching and retry state and
  requests missing or incompatible models immediately. Publication checks
  the live epoch independently. The first accepted model in the new epoch
  clears the other old slot. Late old-epoch results cannot replace a
  current-epoch publication. Epoch UUIDs are never ordered numerically.
  Restore procedures still require epoch rotation.
- The poller and both slots have independent failure counts. On consecutive
  failures each retry delay is a uniform 80–100% of the exponential ceiling
  (5, 10, 20, 40, 80, 160, 300 seconds by default). Retry time is a lower
  bound on scheduling. Poll failure preserves pending work. A failed build
  retains the previous valid publication. Recovery clears the corresponding
  backoff. There is no retry limit or growing queue.

### Execution and shutdown

The event loop handles timers and small metadata updates. A one-thread
poll executor and a separate two-thread build executor run synchronous
work. One coroutine per slot awaits each submission to completion before
submitting again. At most one poll and two builds are outstanding. Every
database read has its own session. Builders keep the read-only REPEATABLE
READ input snapshot and return the connection before fitting. The manager
still enforces one build per slot and holds no lock during I/O or scoring.

The recommendation route and authentication dependency are synchronous
FastAPI callables. FastAPI dispatches them through its request thread pool.
The Phase 6.5 route owns one session for account checks and scoring.
It never hands that session to refresh threads. Cache eligibility preserves
the Phase 6.3 distinction between cold start and degraded popularity.

Normal shutdown fences new builds and publication first, cancels poll and
timer coroutines, discards pending batches, joins both executors off-loop,
releases manager-owned model references and closes Redis. Cancellation
cannot stop a running database call or CPU fit. Shutdown waits for those
calls and their session cleanup. There is no hard deadline. A hung driver
or fit can delay shutdown, and forced process termination cannot guarantee
cleanup. Existing reader references survive manager shutdown.

Each application process polls and fits independently. Concurrent builds
can compete with requests for database connections, CPU, the Python GIL
and memory. Budget for both old and new models and temporary build inputs
per process. Validate aggregate resource use and refresh skew before scaling
worker count. There is no distributed locking or artifact sharing.

### Internal status and validation

From the application event loop, use `coordinator.status("content")`,
`coordinator.status("collaborative")` and `coordinator.poll_status()`.
Status includes desired and published epochs and generations, signed lag
within an epoch, freshness relative to the last observation, active and
pending flags, deadline, start, duration, last publication, failure class,
consecutive failures and retry time. Poll status includes last success
and next attempt. Times are process-local monotonic seconds. During outages,
use the poll status to interpret stale observations. Request-time checks
use the database directly. Structured log records include target changes,
build starts and completions, first failures and poll recovery. Repeated
build failures use debug level. No public diagnostics endpoint was added.

```bash
cd /home/neeraj/Storage/Unified_entertainment_platform/backend
source .venv/bin/activate
export TMPDIR=/home/neeraj/Storage/pg-tmp
mkdir -p "$TMPDIR"
python -m pytest -q tests/test_model_refresh.py tests/test_model_lifecycle.py \
  tests/test_content_projection.py tests/test_recommendation_retrieval.py tests/test_benchmark.py
python -m pytest -q tests
```

The PostgreSQL integration test uses a disposable migrated cluster. It
checks empty initialization, mixed inserts, a committed title change and
a rating mutation against actual model inputs and published generations.
No live migration or manual rebuild is needed.

The Phase 6.4 sandbox run passed all 62 socket-independent focused cases.
The full run collected 219 tests and reported 160 passes, eight failures
and 51 setup errors. All 59 unsuccessful cases reported PostgreSQL Unix
socket bind denial. The runs used a temporary process-only 5 ms selector
polling cap for sandbox asyncio wakeups. Run the commands above normally
on a socket-capable host to verify the five remaining focused cases and
the complete suite.

## Phase 6.3 — process-local model lifecycle

The manager still supports explicit synchronous initialization for isolated
callers. Phase 6.4 supersedes the original synchronous application startup.
A failed build records an exception class without retaining exception frames
or inputs. The existing Phase 6.2 schema at `b642df19a702` is required.

### Ownership and input consistency

| Slot | Version | Detached inputs | Construction |
|---|---|---|---|
| content | epoch, content_generation | ID-ordered FeatureValues and existing batched metadata queries | Weighted text and sparse English-stop-word TF-IDF |
| collaborative | epoch, ratings_generation | Scalar user, entertainment and rating rows | Existing per-user averages, centered item vectors, norms and candidate index |

Each `build_candidate(engine, kind)` opens its own SQLAlchemy session.
PostgreSQL runs SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY
before the first SELECT. The generation read pins the snapshot used by
every projection. Both loaders materialize their results. The transaction
ends and the connection returns to the pool before text assembly, fitting
or vector construction. No ORM objects, lazy relationships, sessions or
database cursors enter published state. SQLite tests seed versions
explicitly and do not establish PostgreSQL isolation.

The frozen candidate pairs its payload with the input version. An empty
catalog, empty vocabulary or zero rating rows produces a versioned empty
slot. This is a successful observation of empty inputs. Other construction
errors leave the previous publication intact. A catalog-only change does
not require rebuilding either model. Account revisions and user preference
generations remain separate from the global model versions.

### Synchronization and publication

- `manager.build("content")` and `manager.build("collaborative")` run on
  the calling thread. Each slot admits one active build. A busy request
  returns false immediately. The other slot can build independently.
  There is no queue or implicit retry. `status(kind)` returns a frozen
  record with running flag, outcome, error class and last validation
  version when available.
- `publish(candidate)` reads the database again in a fresh transaction
  outside the lock. This validates the epoch and bounds the version.
  It never relabels the inputs. For example, version 11 can replace 10
  while the database is at 12. The observed version is 12 and the
  published version stays 11. A later caller can compare the captured
  state to a fresh global snapshot using `state.freshness(kind, snapshot)`.
- Reject an obsolete epoch, future generation or non-advancing same-epoch
  candidate. The first accepted candidate of a new epoch drops both old
  slots atomically. A delayed validation cannot undo another thread's
  epoch switch. No ordering is inferred between UUIDs. Database commits
  can still occur after validation, so scoring checks versions again.
- The lock protects admission, status, reference capture and replacement.
  Database access, CPU work and scoring run outside it. `capture()` returns
  one immutable state reference. A worker replacing one slot preserves the
  other slot's latest publication. Existing readers keep their references.
  Shutdown clears the manager and rejects late publications. It does not
  cancel work or invalidate objects held by readers. Use a new manager
  for a new lifespan.
- IDs are tuples, lookup maps are read-only proxies, item sets are frozen
  and CSR buffers are marked non-writable. The fitted scikit-learn and
  SciPy objects remain internal read-only resources by contract. Never
  refit them or change their attributes in place.

### Request behavior and limitations

On a miss or bypass, the route passes one captured state to
`recommend_for_user(..., state=state)`. The rating projection and global
generation snapshot share one SELECT. All service queries use the isolation
of their caller. The Phase 6.5 endpoint supplies a single read-only
REPEATABLE READ transaction for the entire operation.

| Inputs at the request snapshot | Action | Internal fallback reason |
|---|---|---|
| User has no ratings | Existing popularity path, possibly empty | cold_start |
| Rated user, either slot missing, empty, stale, ahead or from another epoch | Skip both scorers and use popularity | degraded |
| Both versions match, no candidates | Existing popularity path | no_candidates |
| Both versions match and candidates exist | Original filtering, normalization, 70/30 combination, sorting, limits and batched serialization | None |

`observe=callback` receives a frozen RecommendationInfo with request
generations, both model versions, individual freshness labels and reason.
HTTP responses keep the existing schema. A failed rebuild can still serve
a previous model when its exact version matches. Missing or corrupt global
tracking state raises an error instead of inventing a version.

The fallback can apply to all rated users during a refresh gap.
Long input reads can retain snapshots until projection completes.

### Phase 6.3 validation

Use the configured backend environment and PostgreSQL binaries as a
non-root user. The tests use disposable clusters. No live upgrade is needed.

```bash
cd /home/neeraj/Storage/Unified_entertainment_platform/backend
source .venv/bin/activate
export TMPDIR=/home/neeraj/Storage/pg-tmp
mkdir -p "$TMPDIR"
python -m pytest -q tests/test_model_lifecycle.py tests/test_content_projection.py \
  tests/test_recommendation_retrieval.py tests/test_benchmark.py
python -m pytest -q tests
```

The PostgreSQL interleaving tests commit independent writes between
generation capture and projection for each slot, check read-only and
isolation settings and verify both the old inputs and the next build.
The sandbox denied socket binding. The 52 socket-independent focused cases
passed. The 208-test run reported 150 passes, 8 failures and 50 setup
errors. All 58 unsuccessful cases hit the socket restriction. This run
used a process-only 10 ms selector polling cap because the normal run
stalled in an unrelated asyncio ingestion test. PostgreSQL single-user
mode verified the generated request SQL and the read-only REPEATABLE READ
settings independently. An additional comparison of complete responses to revision
`bb28532` matched for five fixture users at limits 1, 2 and 10.
See [benchmark methodology](BENCHMARKING.md) for isolated model ownership
and the updated build timer. Historical measurements below predate this phase.

## Phase 6.2 — persistent recommendation change tracking

PostgreSQL records changes to recommendation inputs at commit. Phase 6.2
left recommendation serving, cache keys, TTLs, model lifecycle, ranking,
response contracts and worker behavior unchanged. A generation advance alone
does not refresh a model or invalidate the existing Redis keys.

## Schema and identities

Alembic revision `ece1d237e01d` follows `33dbde472556`. Its additive successor is `b642df19a702`. Use PostgreSQL 13+
with the built-in `gen_random_uuid()`. The migration takes SHARE ROW EXCLUSIVE
locks on the source tables while installing triggers and initializing state.
Drain writers and plan for lock acquisition before deployment. Run migrations
as the trusted owner of the existing functions and tables, with the application
schema first, no untrusted CREATE there and no untrusted trigger attachments or
explicit function grants. Audit these before switching to SECURITY DEFINER.
Use a separate runtime role. Media and rating trigger functions and the flush
run as owner with the installation schema followed by pg_temp and implicit
pg_catalog. PUBLIC execute is revoked. Ordinary triggers still fire. Keep
user and log access to the original invoker functions and required preference
table privileges. Allow snapshot SELECTs. Remove runtime global UPDATE access
after cutover and restore it before downgrading. Do not grant membership in
the owner role, broad write roles, DDL, or access to the pending table.
The migration revokes public and direct default table grants there. Audit
subsequent blanket grants. Only trusted maintenance may change tracking state.

| Table | State |
| --- | --- |
| `recommendation_generations` | Three independent VARCHAR(32) keys, catalog, content and ratings. Each BIGINT generation starts at 1. |
| `recommendation_user_generations` | Integer user ID matching users.id with ON DELETE CASCADE. Each existing and new account starts at preference generation 1 with a generated UUID account revision. |
| `recommendation_tracking_epoch` | One true boolean primary key and a generated UUID identifying the installation. |

The internal `recommendation_pending` table is migration-owned and excluded from ORM autogeneration.

Both counter tables enforce non-negative, non-null counters and record
timezone-aware update times. Use the generations for ordering within a
namespace. The timestamps record work inside a transaction and can precede
commit. Global increments coalesce per transaction by default. Preferences remain per statement. An account
recreated with the same integer ID receives a different account revision.

## Event and field coverage

The migration freezes the projections from `app/recommendation/content_metadata.py`,
`feature_builder.py`, `collaborative_engine.py`, `popularity.py` and
`app/utils/media_serializer.py`. Update tracking in a new revision when those
input dependencies change.

| Source tables | Catalog and content on changes to | Catalog only on changes to |
| --- | --- | --- |
| entertainment | id, title, description | poster_url, backdrop_url, release_date, media_type, language, external_id, external_source |
| movie_details | id, entertainment_id | runtime, budget, revenue |
| series_details | id, entertainment_id, series_type, animation_type | number_of_seasons, number_of_episodes |
| book_details | id, entertainment_id, publisher | isbn, pages |
| game_details | id, entertainment_id | — |
| movie_cast, series_cast | id, movie_id or series_id, person_id | character, cast_order |
| movie_crew, series_crew | id, movie_id or series_id, person_id | department, job |
| genres, keywords, people, authors, platforms | id, name | — |
| movie_genres, series_genres | movie_id or series_id, genre_id | — |
| movie_keywords, series_keywords | movie_id or series_id, keyword_id | — |
| book_authors | book_id, author_id | — |
| game_platforms | game_id, platform_id | — |

Each nonempty insert or delete on these 20 tables marks catalog and
content. A feature update marks both. A display-only update marks catalog.
Global +1 entries below apply once per dirty source at deferred flush. This deliberately over-invalidates for unlinked lookup records,
unused details and certain identity substitutions. Shared name changes can
affect many titles. Lookup provider IDs are ignored because these responses
and feature texts do not use them. Media type is display-only in the current
projection, which selects details by their presence.

| Other event | Catalog | Content | Ratings | Preference |
| --- | --- | --- | --- | --- |
| ratings insert, delete or change to id, user_id, entertainment_id or rating | — | — | +1 | +1 per distinct affected surviving user |
| entertainment_logs insert, delete or change to id, user_id, entertainment_id, action or logged_at | — | — | — | +1 per distinct affected surviving user |
| users insert | — | — | — | Create fresh state |
| users delete | — | — | On cascaded rating removal | Remove state by FK |
| entertainment delete | Advances | Advances | On cascaded rating removal | Cascaded ratings and logs advance surviving owners |
| reviews, watchlists, user profile edits, interaction audit timestamps | — | — | — | — |
| Empty statements, duplicate-only inserts, unchanged projections or rolled-back writes | — | — | — | — |

Preference updates cover both owners when ownership changes. Action and
logged_at are conservative because the current seen filter uses membership.
Cascade batches can produce additional trigger executions. Counts are change
tokens, never exact counts of altered business rows.

## Transactions and contention

AFTER STATEMENT triggers read transition relations containing affected rows.
Insert and delete triggers ignore empty sets, including conflict losers.
UPDATE uses EXCEPT ALL over relevant fields, preserving duplicates and
treating paired NULLs as equal. Old and new interaction projections identify
which users changed. Atomic SQL increments run inside the writer transaction.
Missing required counter rows cause errors. Child triggers join surviving
users and only update existing state. They cannot recreate a deleted account.

Direct SQL, normal API writes, bulk inserts, backdrop maintenance and synthetic
rating cleanup all pass through these triggers. The worker's existing page
transaction in `app/services/ingestion_worker.py` includes both the media insert
and fenced progress update. A lost lease, conflict or error rolls back media,
generations and progress together. No trigger contacts Redis or other services.

### Commit and visibility

Statement triggers insert one marker per dirty source with ON CONFLICT DO
NOTHING. The primary key is (top-level xid8, source), with owner and source
checks. The first deferred constraint event deletes and returns this
transaction's markers and updates their counters in C order (catalog, content,
ratings). Subsequent queued events find no work. The increments use the
current locked row, never the transaction ID or start timestamp as a version.
A later-started writer may commit first. Readers see each committed increment
with its data. Repeatable-read readers retain their original view until the
next transaction. Conflicting higher-isolation writers may abort.

A missing affected global counter fails the flush, potentially at COMMIT.
Missing surviving preference state fails immediately. No implicit repairs.
Epoch and unrelated state are checked by the relevant inspection queries,
not every write. A savepoint rollback undoes only changes since the savepoint,
including marker creation or draining and counter updates. Full abort also
undoes forced flushes. Successful commits leave no markers. There is no
session cache to clear. Always end or roll back pooled transactions before
reuse, including after commit errors.

A writing transaction can see changed business rows and new preference
values alongside old global values. Use a fresh committed read for publishing
snapshots. SET CONSTRAINTS rec_flush IMMEDIATE drains work early and later
changes can advance the same source again. Returning to DEFERRED starts
another coalescing interval. Locks from earlier flushes persist until transaction
end. Avoid forcing constraints to inspect versions.

Preferences lock surviving users' tracking rows by ascending ID per statement.
Normal deferred execution takes global locks after ordinary business writes.
Order is guaranteed within each flush only. A writer flushing ratings early
then touching catalog can invert another writer's order. A writer holding a
counter and requesting a title held by a committing writer can also form a
cycle. Other deferred triggers, multi-statement preference changes and cascades
can participate. Keep a consistent business lock order, avoid manual counter
locks, keep transactions short and monitor lease headroom and deadlocks.

### Marker maintenance

The logged table adds heap inserts/deletes, index entries and WAL even when
empty at rest. Normal execution queues at most three rows per transaction.
No periodic cleanup DELETE is needed. Any committed marker visible to an
independent reader warrants investigation of privileges and trigger integrity.
Monitor pg_stat_user_tables (n_dead_tup, last_autovacuum, autovacuum_count),
pg_total_relation_size, WAL bytes per page and replication lag during sustained
loads. Vacuum threshold 50 and scale factor 0.01 are starting settings.
Autovacuum runs asynchronously and needs spare capacity. Old snapshots,
long-running writers and replication slots can delay reclamation. Watch
backend_xmin, transaction age and idle-in-transaction sessions. Tune from
observed churn and use regular VACUUM when needed. TRUNCATE is blocked.
Short disposable runs do not establish sustainable WAL or storage cost.

`app/services/ingestion_errors.py` classifies 40P01 and 40001 as transient.
The ingestion worker uses its existing bounded attempt policy when it still
owns the job. There is no new automatic transaction retry for API services
or standalone scripts. On failure roll back the whole transaction and
reassess idempotency before retrying. Existing bulk wrappers can return
failure results to their callers. A failed SQL statement cannot commit its
business changes independently of its tracking work.

## Phase 6.2 closure runbook

The final architecture at `b642df19a702` is accepted. The original 10%
performance criterion passed 9/12 configurations and remains unmet overall.
Accepted Phase 10 technical debt covers ordinary two-worker −12.46%, forced
duplicate two-worker −20.64% and forced duplicate four-worker −28.64%.
Four-worker ordinary retained 97.78% of baseline throughput and reduced
logged waits 99.31% versus immediate tracking. No controlled concurrent
deadlocks were recorded. Short synthetic SQL trials do not establish
production lease margins, sustained vacuum capacity or the precise cause
of the losses. See [the preserved investigation](GENERATION_CONTENTION.md).
No more performance runs are required for closure.

The disposable single-backend mixed check passed 100 commits, 2,000 titles,
100 rating mutations and an expired-lease rollback. Every commit verified
generation totals, stable account identity and epoch, marker cleanup and
lease validity. Concurrent deadlock and worker checks require local sockets.
The earlier local result of 186 passing tests predates two new checks.
The Phase 6.2 suite collected 188. All 15 focused socket-free migration and snapshot tests passed. Run as a non-root user with PostgreSQL server
and client binaries on PATH and the normal backend environment configured.
The pinned runtime includes Alembic, Mako and MarkupSafe. Development
requirements include runtime, pytest and pytest-asyncio. Benchmark scripts
use existing dependencies. TMPDIR controls temporary cluster data. Tests
and benchmarks clean private directories on exit. Long paths use a short
private socket directory under /tmp unless TEST_PG_SOCKET_DIR is set.

### Local validation

```bash
cd /home/neeraj/Storage/Unified_entertainment_platform/backend
source .venv/bin/activate
export TMPDIR=/home/neeraj/Storage/pg-tmp
mkdir -p "$TMPDIR"
python -m pip install -r requirements-dev.txt
python -m pip check
python -m alembic heads
python -m pytest -q tests
```

Require a clean result without skipped database tests. To isolate the new
checks, run the following. The parallel case runs two 50-page workers and
50 rating writes. A deadlock, timeout, lease failure, lost increment or
remaining marker fails the test. It uses the real worker page transaction.

```bash
python -m pytest -q tests/test_generation_migrations.py::test_bounded_mixed_commits \
  tests/test_recommendation_generations.py::test_bounded_mixed_workers
```

### Operator backup and preflight

Use the same Bash session for all deployment blocks. Stop writers, drain
transactions and review the role restrictions above. Use the trusted owner
and confirm the database identity before continuing. The helper derives
libpq options from the same backend configuration as Alembic and passes
the password through the child environment. Keep the backup outside the
repository in protected storage. These commands assume psycopg2.

```bash
set -euo pipefail
umask 077
phase62_pg() {
  python - "$@" <<'PY'
import os, sys
from psycopg2.extensions import make_dsn
from app.database.database import engine
args, options = engine.dialect.create_connect_args(engine.url)
if args:
    raise SystemExit("Expected an explicit PostgreSQL database URL")
password = options.pop("password", None)
if password is not None:
    os.environ["PGPASSWORD"] = password
os.execvp(sys.argv[1], [*sys.argv[1:], "--dbname=" + make_dsn(**options)])
PY
}
phase62_query() { phase62_pg psql -X -v ON_ERROR_STOP=1 -At -c "$1"; }
phase62_query 'SELECT current_database(), current_user, current_schema(), inet_server_addr(), inet_server_port()'
python -m alembic current
rev=$(phase62_query 'SELECT version_num FROM alembic_version')
case "$rev" in
  33dbde472556|ece1d237e01d) ;;
  *) echo "Stop and review current revision $rev" >&2; exit 1 ;;
esac
backup=$(mktemp -d "$HOME/phase62-backup.XXXXXXXX")
echo "$backup"
phase62_pg pg_dump --format=custom --file="$backup/database.dump"
pg_restore --list "$backup/database.dump" > "$backup/contents.txt"
test -s "$backup/contents.txt"
sha256sum "$backup/database.dump" > "$backup/database.sha256"
sha256sum -c "$backup/database.sha256"
state_sql="SELECT epoch FROM recommendation_tracking_epoch;
SELECT name,generation FROM recommendation_generations ORDER BY name;
SELECT user_id,account_revision,preference_generation FROM recommendation_user_generations ORDER BY user_id"
if [[ "$rev" == ece1d237e01d ]]; then
  phase62_query "$state_sql" > "$backup/state.before"
fi
python -m alembic upgrade "$rev:b642df19a702" --sql > "$backup/upgrade.sql"
less "$backup/upgrade.sql"
```

The archive listing and checksum verify readability of the table of contents
and file integrity. They do not establish restorability. Follow the site's
restore rehearsal procedure. A database dump excludes cluster-wide roles.
If already at the head, skip application and use read-only checks.

### Operator application and verification

Only after successful validation, backup and SQL review, with writers
still stopped, run the pinned upgrade. Keep writers stopped on any mismatch.

```bash
test "$(phase62_query 'SELECT version_num FROM alembic_version')" = "$rev"
python -m alembic upgrade b642df19a702
python -m alembic current
test "$(phase62_query 'SELECT version_num FROM alembic_version')" = b642df19a702
phase62_query "$state_sql" > "$backup/state.after"
if [[ "$rev" == ece1d237e01d ]]; then
  diff -u "$backup/state.before" "$backup/state.after"
else
  test "$(phase62_query 'SELECT count(*) FROM recommendation_generations WHERE generation=1')" = 3
  test "$(phase62_query 'SELECT count(*) FROM recommendation_user_generations WHERE preference_generation<>1')" = 0
fi
test "$(phase62_query 'SELECT count(*) FROM recommendation_pending')" = 0
test "$(phase62_query "SELECT count(*) FROM pg_trigger WHERE tgrelid='recommendation_pending'::regclass AND tgname='rec_flush' AND tgdeferrable AND tginitdeferred AND tgenabled='O'")" = 1
test "$(phase62_query "SELECT count(*) FROM users u FULL JOIN recommendation_user_generations g ON g.user_id=u.id WHERE u.id IS NULL OR g.user_id IS NULL OR g.account_revision='00000000-0000-0000-0000-000000000000' OR g.preference_generation<1")" = 0
python -m app.scripts.recommendation_generations
python -m app.scripts.recommendation_generations --verify-accounts
python -m alembic check
```

Confirm the CLI shows a valid epoch and all three counters. Review application
role permissions before resuming writers. If already deployed, use the
head, queue, trigger, user coverage and CLI checks independently. Comparing
old state requires a snapshot taken with writers drained before migration.

### Read-only inspection

The CLI starts a read-only transaction and prints JSON. The Python module
`app.recommendation.generations` provides `tracking_epoch(db)`,
`global_snapshot(db)`, `user_snapshot(db, user_id)` and
`combined_snapshot(db, user_id)`. Each snapshot is one SELECT with no
autoflush. A combined snapshot reads global and account state at one statement
snapshot. A missing account, missing counter, negative count, or missing or
nil UUID raises `InvalidGenerationState` for the requested state. Missing
tables or unavailable databases produce database errors. The CLI exits with
an error instead of substituting zero. Alembic metadata checks cover mapped
tables. Verify trigger behavior separately with integration tests.

## Maintenance, restore and rollback

TRUNCATE is blocked on all 23 source tables, the three state tables and the pending table,
including cascading truncations that reach them. Use ordinary transactional
DELETE where appropriate. Do not disable triggers, change replication role,
or directly reset counters as a shortcut. Restrict tracking DML to trusted
roles. Privileged operations bypassing triggers require a controlled reset.

A restore can bring back a previously used epoch and counters. **Rotate the
epoch after every restore or clone before serving cached recommendations.**
Keep writers and cache consumers stopped, verify tracking integrity
and use a maintenance transaction on the restored database only.

```sql
BEGIN;
UPDATE recommendation_tracking_epoch SET epoch = gen_random_uuid()
WHERE singleton RETURNING epoch;
COMMIT;
```

Require exactly one new UUID and verify it using the inspection CLI. The v2
cache includes the epoch and account revision. Discard old derived model
state after restoration. Rotation alone does not repair missing rows or
triggers. For an incomplete restore, reinstall tracking with all consumers
stopped and verify coverage before resuming. Legacy v1 entries remain unreachable.

Drain writers before downgrading b642df19a702 to ece1d237e01d. The migration
locks and checks the empty queue, restores immediate invoker updates and drops the
queue and flush function. Global totals, epoch and account state survive
both directions. The safer function search path and restricted PUBLIC execute
remain. Review role grants separately. Going further destroys that continuity.

For application rollback the additive tables may remain installed. For
schema rollback, stop writers and any generation consumers, back up state,
confirm the database is exactly at `ece1d237e01d` and review
`alembic downgrade ece1d237e01d:33dbde472556 --sql`. Only after approval use
`alembic downgrade 33dbde472556`. This drops tracking triggers, functions and
tracking state. Source data and ingestion jobs remain intact. Reinstalling
initializes from current users with a new epoch and new account revisions.

## Test coverage and historical validation

- `test_generation_migrations.py` applies Alembic-rendered SQL with
  PostgreSQL single-user mode. It tests upgrade with existing rows, downgrade,
  reinstallation, fresh accounts, ID reuse, bulk ratings, ownership changes,
  logs, all four media types, links, shared lookups, feature and display
  updates, duplicates, no-ops, ignored writes, cascades, missing counters,
  failed transactions, a SQL simulation of a rejected checkpoint and TRUNCATE.
- `test_recommendation_generations.py` checks the single-query snapshot and
  missing-state contract on SQLite. Separate barrier-synchronized PostgreSQL
  tests use the actual worker and independent sessions to check stale
  checkpoints, duplicate races, concurrent rating increments and simultaneous
  ingestion. The existing worker tests continue to cover lease recovery.
- The original Phase 6.2 sandbox run had 117 passing tests and 47 setup errors. All 47 failed at
  private PostgreSQL socket binding, including the two new multi-session tests.
  Six single-user PostgreSQL tracking tests and the SQLite utility test passed.
  The full run used a temporary selector polling workaround for blocked
  asyncio wakeups. Re-run normally on a host that permits Unix sockets.

## Historical transaction benchmark at ece1d237e01d

The harness initializes new private clusters, installs the parent or tracking
revision from offline SQL and supplies deterministic movie data. It accepts
no application DSN. Each trial seeds people, a genre, a keyword and a running
job per worker. It verifies the committed title count, checkpoint versions and
exact catalog/content generation totals. The ordinary and large cases insert
20 titles with one genre and one keyword each. Each title has 5 cast and
5 crew credits in ordinary pages, or 50 of each in large pages. Forced
duplicates replay existing identities through ON CONFLICT DO NOTHING.
Prefiltered duplicates execute only the checkpoint, as when no IDs are missing.

These measurements isolate synthetic SQL page transactions including the
conditional job update and commit. They exclude provider fetches, prefilter
reads, Python mapping, ORM round trips and production server networking.
They do not predict end-to-end worker throughput. In single-user mode the
timer uses PostgreSQL clock readings around each transaction. In multi-worker
mode the harness uses independent psycopg2 clients, synchronized starts and
elapsed wall time. Workers insert disjoint titles and contend on global
counters. The harness counts logged lock waits above 1 ms including warmups.
A deadlock aborts the trial. Changing deadlock_timeout can itself affect
performance. Compare revisions within the same mode.

### Observations on PostgreSQL 18.7, single-user mode

Seven paired trials alternated revision order. Each scenario discarded five
warmups per trial and measured 40 pages, giving 280 pages per revision per
scenario. Latency is pooled median / interpolated p95 in ms. Rates are median
trial throughput ± population standard deviation across trials. Changes use
the ratio of the two median rates. Duplicate rates count attempted titles per
second. Both duplicate scenarios imported zero titles.

| 20-title page | Parent ms | Tracked ms | Parent titles/s | Tracked titles/s | Rate change | Catalog / content increments per page |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ordinary | 3.895 / 5.013 | 4.381 / 5.420 | 5,005 ± 118 | 4,458 ± 60 | −10.94% | 6 / 6 |
| Large credits | 26.580 / 28.340 | 27.474 / 29.220 | 742 ± 4 | 719 ± 6 | −3.15% | 6 / 6 |
| Forced duplicate | 0.236 / 0.283 | 0.254 / 0.368 | 83,633 ± 2,218 | 73,886 ± 6,408 | −11.65% | 0 / 0 |
| Prefiltered duplicate | 0.151 / 0.191 | 0.162 / 0.257 | 134,676 ± 9,597 | 118,521 ± 9,414 | −12.00% | 0 / 0 |

**The ≤10% throughput regression target remains unmet.** Large pages passed
in this run. Ordinary pages exceeded the budget in five of seven pairs.
Both duplicate cases had substantial variance. The checkpoint-only control
does not execute a tracking trigger, so attributing its entire difference
to tracking would be misleading. An earlier seven-pair run before inlining
counter updates measured −10.67% ordinary, −2.84% large and −17.00% forced
duplicate. Inlining did not establish a reliable ordinary-page improvement.

In this historical run, private socket binding was denied before the two-worker trial could start.
Concurrent throughput, shared-row waits and deadlocks remain unmeasured.
Do not infer zero contention from a single-user run. The controlled results and closure decision above supersede this early run.
