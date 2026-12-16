import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from app.models.media.entertainment import Entertainment, MediaType
from app.services.ingestion_scheduler import IngestionScheduler, windows
from app.services.ingestion_worker import IngestionWorker
from app.services.providers.tmdb_discovery import InvalidJob, validate
from app.services.providers.tmdb_worker_client import WorkerClient

MOVIE = MediaType.MOVIE
SERIES = MediaType.SERIES
NOW = datetime(2025, 1, 1, tzinfo=timezone.utc)


def test_schedule_due_overlap_and_resume(service, scheduler):
    start = NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))
    scheduler.create("weekly", MOVIE, {"endpoint": "trending", "time_window": "week"},
                     60, next_run_at=start)
    with pytest.raises(IntegrityError):
        scheduler.create("weekly", SERIES, {}, 60)
    assert scheduler.run_once(NOW - timedelta(seconds=1)) == []
    first, = scheduler.run_once(NOW + timedelta(seconds=125))
    assert service.get(first).discovery_params["time_window"] == "week"
    assert scheduler.run_once(NOW + timedelta(seconds=180)) == []
    running = service.claim_next()
    assert scheduler.run_once(NOW + timedelta(seconds=240)) == []
    service.complete(running)
    scheduler.set_enabled("weekly", False)
    assert scheduler.run_once(NOW + timedelta(seconds=300)) == []
    scheduler.set_enabled("weekly", True)
    second, = scheduler.run_once(NOW + timedelta(seconds=301))
    assert second != first
    schedule, = scheduler.list_schedules()
    assert schedule.last_job_id == second
    assert schedule.next_run_at == NOW + timedelta(seconds=360)
    assert schedule.last_run_at == NOW + timedelta(seconds=301)
    for timestamp in (schedule.next_run_at, schedule.last_run_at, schedule.created_at, schedule.updated_at):
        assert timestamp.utcoffset() == timedelta(0)


def test_schedule_validation_and_atomic_rollback(service, scheduler):
    with pytest.raises(ValueError):
        scheduler.create("invalid", MOVIE, {}, 0)
    with pytest.raises(ValueError):
        scheduler.create("naive", MOVIE, {}, 60, next_run_at=NOW.replace(tzinfo=None))
    scheduler.create("atomic", MOVIE, {}, 60, next_run_at=NOW)

    def abort(session):
        raise RuntimeError("abort")

    event.listen(service.sessions, "before_commit", abort)
    try:
        with pytest.raises(RuntimeError, match="abort"):
            scheduler.run_once(NOW)
    finally:
        event.remove(service.sessions, "before_commit", abort)
    assert not service.list_by_status("pending")
    assert scheduler.list_schedules()[0].last_run_at is None
    assert len(scheduler.run_once(NOW)) == 1


def test_concurrent_schedulers(postgres_service):
    scheduler = IngestionScheduler(postgres_service.sessions)
    scheduler.create("exclusive", MOVIE, {}, 60, next_run_at=NOW)
    locked, release = Event(), Event()

    @event.listens_for(postgres_service.sessions, "before_commit")
    def pause(session):
        if not locked.is_set():
            locked.set()
            assert release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(scheduler.run_once, NOW)
        try:
            assert locked.wait(5)
            assert scheduler.run_once(NOW) == []
        finally:
            release.set()
        assert len(first.result()) == 1
    assert len(postgres_service.list_by_status("pending")) == 1


def test_backfill(service, scheduler):
    params = dict(endpoint="discover", start_date="2024-01-30", end_date="2024-03-02",
                  with_original_language="hi", pages=2)
    plan = scheduler.backfill(SERIES, params, "month", dry_run=True)
    assert [(p["start_date"], p["end_date"]) for p in plan] == [
        ("2024-01-30", "2024-01-31"), ("2024-02-01", "2024-02-29"), ("2024-03-01", "2024-03-02")
    ]
    assert list(windows("1999-12-31", "2000-01-01", "year")) == [
        ("1999-12-31", "1999-12-31"), ("2000-01-01", "2000-01-01")
    ]
    assert service.list_by_status("pending") == []
    ids = scheduler.backfill(SERIES, params, "month")
    assert [service.get(i).discovery_params for i in ids] == plan
    service.complete(service.claim_next())
    assert scheduler.backfill(SERIES, params, "month") == []


@pytest.mark.parametrize("media,path,field", [
    (MOVIE, "movie", "primary_release_date"), (SERIES, "tv", "first_air_date")
])
def test_discover_absolute_resume(service, media, path, field):
    if service.sqlite:
        Entertainment.__table__.create(service.sessions.kw["bind"])
    params = dict(endpoint="discover", start_page=498, max_pages=3,
                  start_date="2020-01-01", end_date="2020-12-31",
                  with_genres=[18, 35], with_original_language="fr", sort_by=field + ".asc")
    service.create("TMDB", media, "discover", params)
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"results": [], "total_pages": 800})

    async def run():
        async with WorkerClient(transport=httpx.MockTransport(handler), retries=0) as client:
            worker = IngestionWorker(service, client, "fake")
            assert (await worker.run_once()).cursor == {"page": 499, "done": False}
            return await worker.run_once()

    done = asyncio.run(run())
    assert done.status == "completed" and done.cursor == {"page": 501, "done": True}
    assert [r.url.params["page"] for r in requests] == ["498", "499", "499", "500"]
    for req in requests:
        assert req.url.path == f"/3/discover/{path}"
        assert req.url.params[field + ".gte"] == "2020-01-01"
        assert req.url.params[field + ".lte"] == "2020-12-31"
        assert req.url.params["with_genres"] == "18,35"
        assert req.url.params["with_original_language"] == "fr"
        assert req.url.params["sort_by"] == field + ".asc"


@pytest.mark.parametrize("media,path", [(MOVIE, "movie"), (SERIES, "tv")])
def test_trending(media, path):
    discovery = validate("TMDB", media, "discover", {"endpoint": "trending", "time_window": "week"})
    assert discovery.path == f"trending/{path}/week"
    assert discovery.first == discovery.last == 1


@pytest.mark.parametrize("params", [
    {"start_page": 500, "pages": 2}, {"max_pages": False}, {"start_page": 0},
    {"endpoint": "trending", "time_window": "hour"}, {"pages": 1, "max_pages": 2},
    {"endpoint": "popular", "start_date": "2024-01-01"},
    {"endpoint": "discover", "with_genres": [True]},
    {"endpoint": "discover", "with_original_language": "eng"},
    {"endpoint": "discover", "sort_by": "first_air_date.desc"},
    {"endpoint": "discover", "start_date": "2025-02-29"},
    {"endpoint": "discover", "start_date": "2025-01-01", "end_date": "2024-12-31"},
])
def test_discovery_validation(params):
    with pytest.raises(InvalidJob):
        validate("TMDB", MOVIE, "discover", params)


def test_database_clock_and_default_start(scheduler):
    scheduler.create("immediate", SERIES, {"endpoint": "popular"}, 86400)
    assert len(scheduler.run_once()) == 1
    assert scheduler.run_once() == []
