# Persistent catalog jobs

Alembic revision `e4bb94016cc8` follows `a7f1c20d98b4`. It reuses the
PostgreSQL `mediatype` enum. The index on (status, created_at, id) serves
status listings and oldest-first claims, with id breaking timestamp ties.

## Calling the service

Each IngestionJobService call opens its own SessionLocal session and closes
it before returning. Writes commit on success and roll back on exceptions.
A claim selects one pending row with FOR UPDATE SKIP LOCKED inside the
UPDATE that sets running. None means no immediately claimable job.

Use the returned detached snapshot for each successive write. Every write
after creation increments version. State and version predicates prevent a
late result from an earlier attempt overwriting a new claim. Stop processing
on JobConflict, even if a fresh read shows running.

1. Create a pending job with provider, MediaType, job type and optional
   discovery parameters. Store request settings without API keys.
2. Claim a job. Fetch provider data only after claim_next returns. Keep
   the importer's duplicate lookup and bulk persistence sessions separate.
3. After bulk persistence commits, call update_progress with the next
   cursor and absolute, nondecreasing totals. Save the returned snapshot.
4. Call complete or fail on the latest running snapshot. Both record
   completed_at as the attempt end. Supply a sanitized failure message.
5. Only failed jobs can be requeued. Requeue preserves checkpoints and
   counters, clears attempt timestamps and error, and increments retry_count.
   The default allows three retries after the initial attempt.

## Crash recovery for the future worker

Running jobs currently stay running after a crash. The future worker should
refresh updated_at with a versioned heartbeat during long operations and
serialize heartbeats with checkpoint writes. A recovery pass should select
expired running attempts and conditionally fail each using its observed
version, running status and expiry cutoff in the same UPDATE. If a heartbeat
or checkpoint wins, leave the job alone. Requeue eligible failures through
the normal retry limit and leave exhausted failures visible for review.
Also revisit failed jobs if recovery stops between failure and requeue.

BulkMediaService commits independently of checkpoints. A crash in between
can replay a batch. Resume from the saved cursor and use the existing media
identity constraint and duplicate filtering. A replay may count previously
imported items as skipped. Exact accounting would require coordinating the
media and checkpoint commits.

## Verification

From backend with the project environment configured, run
`.venv/bin/python -m pytest -q -rs tests`. PostgreSQL tests require a
non-root user and initdb, pg_ctl and createdb on PATH. They migrate a
temporary cluster on a private Unix socket with TCP disabled and clone
a separate database for each test. SQLite exercises lifecycle logic only.
