# Persistent catalog ingestion

Run the worker as a standalone process from `backend/` with the existing
application settings, including DATABASE_URL and TMDB_API_KEY. No FastAPI
server or scheduler is required. Each process consumes one job at a time.

## Verify and deploy

Run as a non-root user with initdb, pg_ctl and createdb on PATH.

```bash
source .venv/bin/activate
python -m pytest -q -rs tests
python -m alembic heads
python -m alembic upgrade a98aef2d13cf:e17c1c0a9ea6 --sql
```

The tests mock TMDB and migrate a temporary PostgreSQL cluster on a private
Unix socket with TCP disabled. Each PostgreSQL test gets its own database.
SQLite checks exercise lifecycle and persistence logic. PostgreSQL tests
also exercise row locking and overlapping workers.

Revision `e17c1c0a9ea6` follows `41c3f5ef9b24`. It adds nullable discovery_key
and reported_pages to ingestion_jobs, a unique index for active discovery
keys, and the backfill_plans and backfill_partitions tables. Existing job
values are preserved. If the schedule migration is already installed, use
`python -m alembic upgrade 41c3f5ef9b24:e17c1c0a9ea6 --sql` to preview only
the remaining step. Stop existing producers before upgrading.

Revision `41c3f5ef9b24` adds ingestion_schedules and its due-time index.
Existing catalog and job rows are unchanged.

Revision `a98aef2d13cf` widens only movie_details.revenue from INTEGER to
BIGINT. Allow for an exclusive lock and table rewrite. Stop workers before
upgrading and run diagnose on the pending job before restarting them.
Downgrading fails if any stored revenue exceeds the signed 32-bit range.

Revision `0ded290d5ddc` extends `e4bb94016cc8` with nullable worker_id and
lease_expires_at and an index on (status, lease_expires_at). Stop older
consumers before upgrading. Recovery treats legacy running jobs with no
lease as abandoned. After checking the target database, run manually:

```bash
python -m alembic current
python -m alembic upgrade e17c1c0a9ea6
python -m alembic current
```

## CLI

These commands use the configured database. Worker execution makes real
TMDB requests when it claims a supported job.

```bash
python -m app.scripts.ingestion create movie --endpoint top_rated --pages 2 --max-retries 3
python -m app.scripts.ingestion create series --endpoint popular --pages 1
python -m app.scripts.ingestion worker --once
python -m app.scripts.ingestion status 1
python -m app.scripts.ingestion worker --poll 5 --lease 90 --heartbeat 30 --concurrency 5 --timeout 15 --request-retries 3
```

Replace 1 with the ID printed by create. Status includes the cursor, totals,
owner, expiration, retry count and most recent sanitized failure. An optional
`--worker-id` overrides the per-process UUID. Assign distinct IDs.
`--once` performs recovery, then attempts at most one oldest unlocked job
across the queue, including previously queued jobs. It exits successfully
on an empty queue, completion or graceful stop. A failed or requeued attempt
returns exit code 1. Continuous mode polls after idle or unsuccessful attempts
and immediately checks for work after success. All time options use seconds.

SIGINT and SIGTERM stop polling. An in-flight fetch or retry sleep is
cancelled and the job goes back to pending without spending a retry.
A database write already underway finishes before shutdown. A hard kill
leaves the last committed checkpoint for lease recovery.

## Discovery and historical imports

```bash
python -m app.scripts.ingestion create movie --endpoint trending --time-window day
python -m app.scripts.ingestion create series --endpoint trending --time-window week
python -m app.scripts.ingestion create movie --endpoint discover --start-date 2020-01-01 --end-date 2020-12-31 --genres 18 35 --language fr --sort-by primary_release_date.asc --start-page 3 --max-pages 4
python -m app.scripts.ingestion create series --endpoint discover --start-date 2010-01-01 --end-date 2014-12-31 --language hi --sort-by first_air_date.asc --pages 5
```

The provider is TMDB and the job type is discover for all four endpoints.
Existing popular and top_rated jobs retain their page counts and absolute
next-page cursors. For paginated endpoints, start_page defaults to 1 and
pages defaults to 1. The CLI accepts --max-pages as an alias for --pages.
A start of 3 and count of 4 requests pages 3 through 6 at most. The range
must fit within [pages 1 through 500](https://developer.themoviedb.org/docs/errors).
The worker stops early at the reported total. Trending uses one day or week
snapshot. The [movie](https://developer.themoviedb.org/reference/trending-movies)
and [TV](https://developer.themoviedb.org/reference/trending-tv) trending
references do not document a page parameter.

For filtered discovery, start_date and end_date are inclusive YYYY-MM-DD
bounds. They map to primary_release_date.gte/lte for
[movies](https://developer.themoviedb.org/reference/discover-movie) and
first_air_date.gte/lte for [TV](https://developer.themoviedb.org/reference/discover-tv).
Genres are positive TMDB IDs joined with commas (all requested genres).
Language filters the original language with a lowercase two-letter code.
Both media support popularity, vote_count and vote_average sorts. Movies
also support primary_release_date, revenue, title and original_title.
Series support first_air_date, name and original_name. Append .asc or .desc.

### Queue admission and monitoring

Configure the same values for every scheduler and backfill producer, using
environment variables or backend/.env. Restart processes to pick up changes.

| Setting | Default | Meaning |
| --- | ---: | --- |
| INGESTION_MAX_PENDING | 100 | Maximum total pending jobs before deferring new automatic work |
| INGESTION_MAX_ACTIVE | 100 | Maximum pending plus running jobs created by schedules and backfills |
| INGESTION_BACKFILL_BATCH | 20 | Maximum partition assignments per submission or resume |

Zero pauses new automatic admission for either queue limit. The batch limit
must be positive. Use a smaller --limit per submission if desired.

```bash
python -m app.scripts.ingestion jobs --status pending
python -m app.scripts.ingestion jobs --status running
python -m app.scripts.ingestion jobs --status completed
python -m app.scripts.ingestion jobs --status failed
python -m app.scripts.ingestion queue-stats
python -m app.scripts.ingestion catalog-counts
```

The queue command reports each job state and active_scheduled (including
backfills). Catalog counts group entertainment records by provider and media
type. Monitoring commands do not claim jobs.

Scheduler and backfill producers serialize capacity checks and inserts with
one PostgreSQL transaction advisory lock. Busy schedulers return to polling.
An explicit backfill waits for the lock. Equivalent active work is shared even
at capacity. The SHA-256 key covers provider, media, type, validated endpoint
path, normalized query, and absolute page range. Defaults, sorted unique
genre IDs and equivalent page options produce the same key. A partial unique
index covers active managed jobs. Completed recurring work is eligible for
the next scheduled interval.

Explicit manual job creation remains independent. Existing active manual and
legacy jobs are considered when matching work. Manual creation, recovery
and retries can increase pending counts beyond the admission threshold.
They do not discard or throttle already accepted work. The active managed
count excludes legacy jobs without keys. Deploy all producers together.

### Historical backfills

Preview either mode offline. This prints the initial windows without
database queries, writes, TMDB calls or verified coverage.

```bash
python -m app.scripts.ingestion backfill movie --start-date 2020-01-01 --end-date 2020-12-31 --window month --pages 10 --mode sample --dry-run
python -m app.scripts.ingestion backfill series --start-date 1990-01-01 --end-date 2020-12-31 --window year --pages 25 --mode exhaustive --dry-run
```

To enqueue at most five windows, omit --dry-run. The output includes
plan_id, newly enqueued job IDs, linked existing jobs, capacity deferral and
the next unmaterialized date. Use the returned plan_id below.

```bash
python -m app.scripts.ingestion backfill series --start-date 1990-01-01 --end-date 2020-12-31 --window year --pages 25 --mode exhaustive --limit 5
read -r -p "Plan ID " PLAN_ID
python -m app.scripts.ingestion backfill-status "$PLAN_ID"
python -m app.scripts.ingestion backfill-resume "$PLAN_ID" --limit 5
```

Each submission commits partition assignments, queued jobs and the calendar
cursor together. Identical submissions resume the same plan. A window
deferred at capacity is saved and considered first on resume. Pending,
running and completed matching jobs may be linked to different plans.
Intervals include both endpoints, clip partial months or years, and handle
leap years. The page budget applies per window and defaults to one page.

Run a worker separately. Discovery during ordinary execution records the
highest observed page count with the checkpoint. When total_results is
present the worker also checks the equivalent number of 20-result pages.
The planner itself makes no API requests. Recheck status after worker
execution and repeat bounded resume when capacity is available or the
report indicates resume_required. The recurring scheduler does not submit
additional backfill batches on its own.

* sample is the default. It never reports complete. It returns sampled for
  fully visited samples and partial for truncated or unverifiable windows.
* exhaustive requires page 1. On resume, completed windows exceeding the
  page budget or TMDB's 500-page ceiling split into two inclusive, disjoint
  date ranges. Further resumes repeat this as needed. If one day still
  exceeds the budget, the plan stays partial. Consider a larger page budget
  up to 500 or narrower filters.
* Status lists unresolved date ranges, job IDs and reasons. Failed jobs,
  unknown totals and unvisited pages prevent complete coverage. A failed
  job needs investigation. Resume does not reset retry limits.
* complete means the worker visited all reported pages of every final
  exhaustive partition. TMDB results can change during ingestion, so this
  is a page-coverage measure, not a guarantee of catalog completeness.

### Persistent schedules

```bash
python -m app.scripts.ingestion schedule create daily-movies movie --endpoint trending --time-window day --interval-seconds 86400
python -m app.scripts.ingestion schedule create weekly-tv series --endpoint popular --pages 5 --interval-seconds 604800 --next-run-at 2027-01-01T00:00:00Z --disabled
python -m app.scripts.ingestion schedule list
python -m app.scripts.ingestion schedule enable weekly-tv
python -m app.scripts.ingestion schedule disable weekly-tv
python -m app.scripts.ingestion scheduler --once
python -m app.scripts.ingestion scheduler --poll 30
```

Run the scheduler separately from the worker. No schedules are seeded.
New schedules default to enabled and due immediately. Explicit timestamps
require a UTC offset and are normalized to UTC. Disabling a schedule leaves
queued jobs intact. Re-enabling preserves its due time.

Each poll locks up to 100 due rows with FOR UPDATE SKIP LOCKED. Job creation
and advancing next_run_at commit together. Missed intervals coalesce into
one run on the original cadence. A busy queue leaves the original due
time intact. When an equivalent active job exists, the schedule links to
that job and advances without enqueueing a duplicate. last_run_at records
the last new assignment. Invalid stored settings disable the schedule and
log its ID. SIGINT and SIGTERM stop polling after the current transaction.
Restarting reads persisted due times, including missed and deferred work.

## Job and transaction contract

Unsupported jobs fail permanently. Keep credentials out of job parameters.

1. Each poll recovers up to 100 expired attempts, then claims with
   FOR UPDATE SKIP LOCKED ordered by created_at and id. Claim sets running,
   worker ID, version and expiration in the same transaction.
2. The worker fetches one page, deduplicates IDs and closes the existing-ID
   lookup session before requesting missing metadata. HTTP calls never
   depend on an open database transaction. Heartbeats use independent short
   transactions during fetches and retry waits.
3. One page is one batch. BulkMediaService.insert_tmdb_batch accepts a
   caller-owned session. Its INSERT ON CONFLICT DO NOTHING RETURNING
   identifies rows won by this transaction. Details and associations are
   written only for those rows. The worker passes the same session to
   update_progress. A stale version, expired lease or failed insert rolls
   back the whole page. The original bulk importer retains its own commit.
4. The cursor stores the next page and a done flag. A crash before commit
   can repeat network calls. After commit, resume starts at the next page.
   A committed final page only needs the completion transition. Discovered
   counts unique IDs per committed page, imported counts new catalog rows,
   and skipped counts the remainder, including concurrent insert conflicts.
   An ID recurring on a later page counts again as discovered and skipped.
   TMDB rankings can change between fetches. This is not exactly-once delivery.

## Leases and failures

Service writes own their transactions unless explicitly passed a session.
Use the latest returned snapshot for every update. Running writes check
owner, database-clock expiry, status and version. JobConflict ends the
attempt. Heartbeats and checkpoint writes advance version and renew the
lease serially. The default heartbeat is one third of the lease. Set the
lease comfortably above the longest expected database write, since a page
commit cannot heartbeat concurrently. Minimum lease is three seconds.

Recovery locks expired rows with SKIP LOCKED and checks version and expiry
again during the update. Failure and eligible requeue share a transaction.
Automatic retries preserve checkpoints, counters and the latest sanitized
error. They clear attempt timestamps and increment retry_count. Successful
completion clears the error. Explicit manual requeue retains its original
behavior of clearing the error. Once max_retries is reached, the job
remains failed. The default permits three retries after the initial attempt.

Discovery and metadata GETs share a client. HTTPX phase timeouts default
to 15 seconds. Transport errors, 408, 429 and 5xx get up to three additional
request attempts with exponential full jitter capped at 30 seconds.
Retry-After seconds or HTTP dates impose a minimum cooldown within the
process. Separate workers do not share a rate limiter. Exhausted transient
HTTP failures and recognized database faults such as deadlocks,
serialization failures and dropped connections use the job retry budget.
Data errors, integrity failures and unknown database errors stop the job.
Database diagnostics use SQLSTATE and a fixed description, without raw
exception text, statements or bound values. Other HTTP errors,
including a missing detail record, fail the page and job without automatic
retry. The worker logs sanitized error summaries. A database outage may
prevent failure recording, in which case lease recovery takes over.


## Diagnose a failed page without spending a retry

Stop competing workers first so they cannot pick up a pending job.
Run this from backend, substituting the job ID:

```bash
python -m app.scripts.ingestion diagnose 1
```

The command uses live TMDB requests for the current discovery page and
missing detail records. It uses the existing pre-fetch filter. After the
network calls, a read-only transaction uses PostgreSQL composite types
to check normalized fields. Failed checks are isolated with savepoints.
Output identifies the public TMDB ID, table, column and SQLSTATE. For rejected strings it also reports
the character count and installed column type. No claim,
recovery, catalog write or job update occurs. Exit codes are 0 for no
type mismatch, 1 for findings and 2 for a diagnostic error.

This checks input type conversion only. It cannot reproduce changed TMDB
rankings, historical payloads, triggers or constraints across records.
An empty result does not establish that retrying the job is safe.

## Movie and series cast descriptions

The migration chain is `e17c1c0a9ea6` → `71c9276fb4be` → `33dbde472556`.
Revision `71c9276fb4be` widens only `movie_cast.character`. Its successor
`33dbde472556` widens only `series_cast.character`. Both columns are nullable
PostgreSQL `TEXT` after both revisions. Ingestion preserves multiple roles,
empty strings and SQL NULL.

For a database already at the movie revision, preview the series change
with `alembic upgrade 71c9276fb4be:33dbde472556 --sql` from the backend
directory. After approval, run `alembic upgrade 33dbde472556`. A fresh
database can use the same upgrade command to run the full chain.
Verify with `alembic current` and `alembic check`. Use
`python -m app.scripts.ingestion diagnose JOB_ID` to check the next
uncommitted page. Schema changes do not requeue jobs.

Before considering a downgrade, check the affected table for each step.

```sql
SELECT 'movie_cast' AS source, count(*) AS oversized
FROM movie_cast WHERE char_length(character) > 255
UNION ALL
SELECT 'series_cast', count(*)
FROM series_cast WHERE char_length(character) > 255;
```

Downgrading to `71c9276fb4be` checks only series credits and leaves movie
credits as TEXT. The next step back to `e17c1c0a9ea6` checks movie credits.
Each step rejects values longer than 255 characters, including trailing
spaces, before narrowing its column to `VARCHAR(255)`.
