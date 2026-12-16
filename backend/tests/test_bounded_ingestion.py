import asyncio
import json
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from app.models.ingestion_backfill import BackfillPartition
from app.models.ingestion_job import IngestionJob
from app.models.media.entertainment import Entertainment, MediaType
from app.scripts.ingestion import main, poll_schedules
from app.services.ingestion_backfill import Backfills
from app.services.ingestion_queue import catalog_counts, discovery_key, queue_stats
from app.services.ingestion_scheduler import IngestionScheduler
from app.services.ingestion_worker import IngestionWorker
from app.services.providers.tmdb_worker_client import WorkerClient

MOVIE = MediaType.MOVIE
NOW = datetime(2025, 3, 1, tzinfo=timezone.utc)
DATES = dict(endpoint="discover", start_date="2024-02-01", end_date="2024-02-29")


def test_identity_and_offline_preview():
    a = dict(DATES, with_genres=[28, 18, 28], pages=2)
    b = dict(DATES, with_genres=[18, 28], start_page=1, max_pages=2, sort_by="popularity.desc")
    assert discovery_key(MOVIE, a) == discovery_key(MOVIE, b)
    assert discovery_key(MOVIE, a) != discovery_key(MediaType.SERIES, a)
    assert discovery_key(MOVIE, a) != discovery_key(MOVIE, dict(a, pages=3))
    with patch("httpx.AsyncClient.get", side_effect=AssertionError):
        assert Backfills(None).preview(MOVIE, DATES, "month", "sample") == [DATES]
    with pytest.raises(ValueError):
        Backfills(None).preview(MOVIE, dict(DATES, start_page=2), "month", "exhaustive")


def test_global_schedule_identity_and_recurrence(scheduler, service):
    scheduler.create("first", MOVIE, DATES, 60, next_run_at=NOW)
    scheduler.create("second", MOVIE, dict(DATES, pages=1, sort_by="popularity.desc"), 60,
                     next_run_at=NOW)
    first, = scheduler.run_once(NOW)
    assert {s.last_job_id for s in scheduler.list_schedules()} == {first}
    assert scheduler.backfill(MOVIE, DATES, "month") == []
    job = service.claim_next()
    with pytest.raises(IntegrityError), service.sessions.begin() as db:
        db.add(IngestionJob(provider="TMDB", job_type="discover", media_type=MOVIE,
                            discovery_key=job.discovery_key))
    assert scheduler.run_once(NOW + timedelta(seconds=60)) == []
    service.complete(job)
    second, = scheduler.run_once(NOW + timedelta(seconds=120))
    assert first != second


@pytest.mark.parametrize("pending,active", [(1, 10), (10, 1)])
def test_capacity_and_deferred_restart(scheduler, service, pending, active):
    scheduler.create("first", MOVIE, {}, 86400, next_run_at=NOW)
    scheduler.create("later", MOVIE, {"endpoint": "popular"}, 60, next_run_at=NOW)
    bounded = IngestionScheduler(service.sessions, max_pending=pending, max_active=active)
    first, = bounded.run_once(NOW)
    assert first == service.list_by_status("pending")[0].id
    deferred = bounded.list_schedules()[1]
    assert deferred.next_run_at == NOW and deferred.last_run_at is None
    job = service.claim_next()
    if active == 1:
        assert bounded.run_once(NOW) == []
    service.complete(job)
    restarted = IngestionScheduler(service.sessions, max_pending=pending, max_active=active)
    assert len(restarted.run_once(NOW + timedelta(seconds=121))) == 1
    assert restarted.list_schedules()[1].next_run_at == NOW + timedelta(seconds=180)


def test_persistent_batches_and_queue_stats(service):
    params = dict(DATES, end_date="2024-06-15")
    planner = Backfills(service.sessions, max_pending=2)
    first = planner.submit(MOVIE, params, "month", "sample", 1)
    key = first["plan_id"]
    assert len(first["enqueued"]) == 1
    assert planner.status(key)["next_date"] == "2024-03-01"
    again = Backfills(service.sessions, max_pending=2)
    second = again.resume(key, 3)
    assert len(second["enqueued"]) == 1 and second["deferred"]
    assert again.resume(key, 2)["enqueued"] == []
    assert queue_stats(service.sessions)["active_scheduled"] == 2
    service.complete(service.claim_next())
    third = again.resume(key, 1)
    assert service.get(third["enqueued"][0]).discovery_params["start_date"] == "2024-04-01"
    assert queue_stats(service.sessions)["pending"] == 2
    with pytest.raises(ValueError):
        again.resume(key, 0)


def execute_page(service, total, results=None):
    def handler(req):
        assert req.url.path == "/3/discover/movie"
        return httpx.Response(200, json=dict(results=[], total_pages=total, total_results=results))

    async def run():
        async with WorkerClient(transport=httpx.MockTransport(handler)) as client:
            return await IngestionWorker(service, client, "fake").run_once()
    job = asyncio.run(run())
    assert job.status == "completed"
    return job


def prepare_catalog(service):
    if service.sqlite:
        Entertainment.__table__.create(service.sessions.kw["bind"])


@pytest.mark.parametrize("total,results,reason", [
    (3, None, "configured page budget"), (501, None, "provider page limit"),
    (500, 10001, "provider page limit"),
])
def test_overflow_and_resumable_subdivision(service, total, results, reason):
    prepare_catalog(service)
    planner = Backfills(service.sessions)
    key = planner.submit(MOVIE, DATES, "month", "exhaustive", 1)["plan_id"]
    execute_page(service, total, results)
    status = planner.status(key)
    assert status["coverage"] == "resume_required"
    assert status["issues"][0]["reason"] == reason
    assert len(planner.resume(key, 1)["enqueued"]) == 1
    first = execute_page(service, 1)
    assert first.discovery_params["end_date"] == "2024-02-15"
    assert planner.status(key)["counts"]["waiting"] == 1
    assert len(Backfills(service.sessions).resume(key, 1)["enqueued"]) == 1
    last = execute_page(service, 1)
    assert last.discovery_params["start_date"] == "2024-02-16"
    assert last.discovery_params["end_date"] == "2024-02-29"
    assert planner.status(key)["coverage"] == "complete"
    assert planner.resume(key, 2)["enqueued"] == []


@pytest.mark.parametrize("mode,total,expected", [
    ("sample", 1, "sampled"), ("sample", 3, "partial"), ("exhaustive", 900, "partial")
])
def test_sampling_and_irreducible_day(service, mode, total, expected):
    prepare_catalog(service)
    planner = Backfills(service.sessions)
    params = dict(DATES, end_date=DATES["start_date"]) if mode == "exhaustive" else DATES
    key = planner.submit(MOVIE, params, "month", mode, 1)["plan_id"]
    execute_page(service, total)
    assert planner.status(key)["coverage"] == expected
    assert planner.resume(key, 1)["enqueued"] == []


def test_catalog_counts(service):
    prepare_catalog(service)
    with service.sessions.begin() as db:
        for i, media in enumerate([MOVIE, MOVIE, MediaType.SERIES]):
            db.add(Entertainment(title="Title", media_type=media, external_source="TMDB", external_id=str(i)))
    assert {r["media_type"]: r["count"] for r in catalog_counts(service.sessions)} == {"movie": 2, "series": 1}


def test_concurrent_backfill_and_schedule(postgres_service):
    sessions = postgres_service.sessions
    scheduler = IngestionScheduler(sessions, max_pending=1)
    scheduler.create("one", MOVIE, dict(DATES, pages=1), 60, next_run_at=NOW)
    start = Barrier(2)

    def submit():
        start.wait(timeout=5)
        return Backfills(sessions, max_pending=1).submit(MOVIE, DATES, "year", "sample", 1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        other = pool.submit(submit)
        start.wait(timeout=5)
        scheduler.run_once(NOW)
        result = other.result()
    scheduler.run_once(NOW)
    only, = postgres_service.list_by_status("pending")
    with sessions() as db:
        assert db.scalar(select(BackfillPartition.job_id).where(
            BackfillPartition.plan_id == result["plan_id"])) == only.id
    assert scheduler.list_schedules()[0].last_job_id == only.id


def test_concurrent_scheduler_limit(postgres_service):
    sessions = postgres_service.sessions
    scheduler = IngestionScheduler(sessions, max_pending=1)
    for i in range(3):
        scheduler.create(str(i), MOVIE, {"pages": i + 1}, 60, next_run_at=NOW)
    start = Barrier(2)

    def tick():
        start.wait(timeout=5)
        return IngestionScheduler(sessions, max_pending=1).run_once(NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(tick) for _ in range(2)]
        assert sum(len(result.result()) for result in results) == 1
    assert queue_stats(sessions)["pending"] == 1
    assert sum(s.last_run_at is None for s in scheduler.list_schedules()) == 2


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_scheduler_signal_finishes_current_iteration(sig):
    handlers = {}
    calls = []

    def tick():
        handlers[sig](sig, None)
        calls.append("finished")
        return []

    with patch("signal.signal", side_effect=lambda number, fn: handlers.update({number: fn})):
        poll_schedules(SimpleNamespace(run_once=tick), SimpleNamespace(once=False, poll=60))
    assert calls == ["finished"]


def test_backfill_rollback_and_completed_reuse(service):
    params = dict(DATES, end_date="2024-03-31")
    planner = Backfills(service.sessions)
    key = planner.submit(MOVIE, params, "month", "sample", 1)["plan_id"]

    def abort(session):
        raise RuntimeError("abort")

    event.listen(service.sessions, "before_commit", abort)
    try:
        with pytest.raises(RuntimeError, match="abort"):
            planner.resume(key, 1)
    finally:
        event.remove(service.sessions, "before_commit", abort)
    assert planner.status(key)["next_date"] == "2024-03-01"
    assert queue_stats(service.sessions)["pending"] == 1
    assert len(planner.resume(key, 1)["enqueued"]) == 1
    service.complete(service.claim_next())
    reused = planner.submit(MOVIE, DATES, "year", "sample", 1)
    assert reused["linked"] == 1 and not reused["enqueued"]
    assert planner.status(reused["plan_id"])["coverage"] == "partial"


def test_monitoring_cli_and_bounded_preview(scheduler, service, capsys):
    prepare_catalog(service)

    def invoke(*args):
        with (patch("sys.argv", ["ingestion", *args]),
              patch("app.scripts.ingestion.IngestionJobService", return_value=service),
              patch("app.scripts.ingestion.IngestionScheduler", return_value=scheduler)):
            main()
        return json.loads(capsys.readouterr().out)

    options = ("backfill", "movie", "--start-date", "2024-01-01", "--end-date", "2024-02-20")
    with patch.object(service.sessions, "begin", side_effect=AssertionError):
        assert invoke(*options, "--dry-run")["coverage"] == "unverified"
    assert invoke("queue-stats")["pending"] == 0
    result = invoke(*options, "--limit", "1")
    assert invoke("jobs", "--status", "pending")["id"] == result["enqueued"][0]
    assert invoke("backfill-status", result["plan_id"])["coverage"] == "resume_required"
    assert len(invoke("backfill-resume", result["plan_id"], "--limit", "1")["enqueued"]) == 1
    assert invoke("queue-stats")["active_scheduled"] == 2
    assert invoke("catalog-counts") == []
