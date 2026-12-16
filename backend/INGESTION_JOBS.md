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
python -m alembic upgrade 0ded290d5ddc:a98aef2d13cf --sql
```

The tests mock TMDB and migrate a temporary PostgreSQL cluster on a private
Unix socket with TCP disabled. Each PostgreSQL test gets its own database.
SQLite checks exercise lifecycle and persistence logic. PostgreSQL tests
also exercise row locking and overlapping workers.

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
python -m alembic upgrade a98aef2d13cf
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

## Job and transaction contract

Only provider TMDB, type discover and media movie or series are supported.
Discovery parameters are endpoint (top_rated by default, or popular) and
pages (default 1, integer 1 through 500). Processing starts at page 1 and
stops at the smaller of the requested count and TMDB's reported total.
See [TMDB pagination errors](https://developer.themoviedb.org/docs/errors).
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
Output identifies the public TMDB ID, table, column and SQLSTATE. No claim,
recovery, catalog write or job update occurs. Exit codes are 0 for no
type mismatch, 1 for findings and 2 for a diagnostic error.

This checks input type conversion only. It cannot reproduce changed TMDB
rankings, historical payloads, triggers or constraints across records.
An empty result does not establish that retrying the job is safe.
