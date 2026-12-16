from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy import event, update
from sqlalchemy.exc import IntegrityError

from app.models.ingestion_job import IngestionJob
from app.models.media.entertainment import MediaType
from app.services.ingestion_job_service import IngestionJobService, JobConflict


def enqueue(service, **kwargs):
    return service.create("TMDB", MediaType.MOVIE, "discover", **kwargs)


def test_defaults_and_persistence(service):
    job = enqueue(service)
    saved = service.get(job.id)
    assert saved is not job
    assert (saved.provider, saved.media_type, saved.job_type) == ("TMDB", MediaType.MOVIE, "discover")
    assert saved.status == "pending"
    assert saved.discovery_params == saved.cursor == {}
    assert saved.items_discovered == saved.items_imported == saved.items_skipped == 0
    assert saved.retry_count == saved.version == 0 and saved.max_retries == 3
    assert saved.created_at and saved.updated_at
    if service.sessions.kw["bind"].dialect.name == "postgresql":
        assert saved.created_at.tzinfo and saved.updated_at.tzinfo
    assert saved.started_at is saved.completed_at is saved.error_message is None
    for values in ({"items_imported": -1}, {"max_retries": -1}, {"status": "unknown"}):
        with pytest.raises(IntegrityError), service.sessions.begin() as db:
            db.execute(update(IngestionJob).where(IngestionJob.id == job.id).values(**values))


def test_transitions_and_progress(service):
    pending = enqueue(service, discovery_params={"year": 2025})
    for change in (service.complete, service.requeue, lambda job: service.fail(job, "error")):
        with pytest.raises(JobConflict):
            change(pending)
    running = service.claim_next()
    assert running.id == pending.id and running.started_at and running.status == "running"
    assert service.claim_next() is None
    assert service.list_by_status("pending") == []
    totals = dict(items_discovered=10, items_imported=6, items_skipped=2)
    progress = service.update_progress(running, cursor={"page": 2}, **totals)
    with pytest.raises(JobConflict):
        service.complete(running)
    with pytest.raises(JobConflict):
        service.update_progress(progress, cursor={}, **dict(totals, items_imported=5))
    saved, = service.list_by_status("running")
    assert saved.cursor == {"page": 2} and saved.discovery_params == {"year": 2025}
    assert (saved.items_discovered, saved.items_imported, saved.items_skipped) == (10, 6, 2)
    done = service.complete(saved)
    assert done.status == "completed" and done.completed_at >= done.started_at
    with pytest.raises(JobConflict):
        service.fail(done, "too late")
    with pytest.raises(JobConflict):
        service.update_progress(done, cursor={}, **totals)


def test_failure_and_retry_limit(service):
    enqueue(service, max_retries=1)
    first = service.update_progress(service.claim_next(), cursor={"page": 3},
                                    items_discovered=4, items_imported=4, items_skipped=0)
    with pytest.raises(ValueError):
        service.fail(first, " ")
    failed = service.fail(first, "timeout")
    assert failed.status == "failed" and failed.completed_at
    assert service.get(first.id).error_message == "timeout"
    assert service.claim_next() is None
    retry = service.requeue(failed)
    assert retry.retry_count == 1 and retry.status == "pending"
    assert retry.error_message is retry.started_at is retry.completed_at is None
    second = service.claim_next()
    assert second.cursor == {"page": 3} and second.items_imported == 4
    with pytest.raises(JobConflict):
        service.complete(first)
    exhausted = service.fail(second, "timeout")
    with pytest.raises(JobConflict):
        service.requeue(exhausted)
    assert service.get(first.id).status == "failed"


def test_concurrent_claims_skip_locked(postgres_service):
    service = postgres_service
    first, second = enqueue(service), enqueue(service)
    locked, release = Event(), Event()

    @event.listens_for(service.sessions, "before_commit")
    def pause_first_commit(session):
        if not locked.is_set():
            locked.set()
            assert release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        claim = pool.submit(service.claim_next)
        try:
            assert locked.wait(5)
            assert service.get(first.id).status == "pending"
            assert service.claim_next().id == second.id
        finally:
            release.set()
        assert claim.result().id == first.id
    assert service.claim_next() is None
    assert [job.id for job in service.list_by_status("running")] == [first.id, second.id]


def test_postgresql_claim_statement():
    from sqlalchemy.dialects import postgresql

    statement = IngestionJobService._claim_statement()
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert sql.startswith("UPDATE ingestion_jobs SET")
    assert "ORDER BY ingestion_jobs.created_at, ingestion_jobs.id" in sql
    assert "LIMIT 1 FOR UPDATE SKIP LOCKED" in sql
    assert "RETURNING ingestion_jobs.id" in sql


def test_claim_rollback_and_zero_retries(service):
    job = enqueue(service, max_retries=0)

    def abort(session):
        raise RuntimeError("commit interrupted")

    event.listen(service.sessions, "before_commit", abort)
    try:
        with pytest.raises(RuntimeError, match="commit interrupted"):
            service.claim_next()
    finally:
        event.remove(service.sessions, "before_commit", abort)

    assert service.get(job.id).version == 0
    running = service.claim_next()
    assert running.id == job.id
    failed = service.fail(running, "provider unavailable")
    with pytest.raises(JobConflict):
        service.requeue(failed)
    assert service.claim_next() is None
