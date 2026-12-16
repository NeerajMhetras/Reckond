import asyncio
import math
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select, update

from app.models.ingestion_job import IngestionJob
from app.models.media.entertainment import Entertainment, MediaType
from app.models.media.movie.movie import MovieDetails
from app.models.media.series.series import SeriesDetails
from app.services.ingestion_job_service import IngestionJobService, JobConflict
from app.services.ingestion_worker import IngestionWorker, InvalidJob, validate
from app.services.providers.tmdb_worker_client import WorkerClient, TransientTMDBError


@pytest.fixture
def jobs(service):
    if service.sqlite:
        engine = service.sessions.kw["bind"]
        for model in (Entertainment, MovieDetails, SeriesDetails):
            model.__table__.create(engine)
    return service


def enqueue(jobs, media=MediaType.MOVIE, pages=1, retries=1):
    return jobs.create("TMDB", media, "discover", {"pages": pages}, max_retries=retries)


def response(request):
    if "page" in request.url.params:
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"total_pages": 2, "results": [{"id": page}] * 2})
    return httpx.Response(200, json={"id": int(request.url.path.split("/")[-1]),
                                     "title": "Film", "name": "Show", "release_date": "2021-01-01"})


async def run_once(jobs, handler):
    async with WorkerClient(transport=httpx.MockTransport(handler), retries=0) as client:
        return await IngestionWorker(jobs, client, "fake").run_once()


@pytest.mark.parametrize("media", [MediaType.MOVIE, MediaType.SERIES])
def test_resume_and_duplicate_filter(jobs, media):
    job = enqueue(jobs, media, pages=5)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if calls[-1].endswith("/2") and calls.count(calls[-1]) == 1:
            return httpx.Response(503)
        return response(request)

    retry = asyncio.run(run_once(jobs, handler))
    assert retry.status == "pending" and retry.retry_count == 1
    assert retry.cursor == {"page": 2, "done": False}
    assert jobs.get(job.id).items_imported == 1
    done = asyncio.run(run_once(jobs, handler))
    assert done.status == "completed" and done.cursor == {"page": 3, "done": True}
    assert done.items_imported == done.items_discovered == 2
    assert sum(path.endswith("/1") for path in calls) == 1
    calls.clear()
    enqueue(jobs, media, pages=2)
    replay = asyncio.run(run_once(jobs, handler))
    assert replay.items_imported == 0 and replay.items_skipped == 2
    assert len(calls) == 2 and all(path.endswith("/top_rated") for path in calls)
    with jobs.sessions() as db:
        assert len(db.scalars(select(Entertainment)).all()) == 2


def expire(jobs, job):
    with jobs.sessions.begin() as db:
        db.execute(update(IngestionJob).where(IngestionJob.id == job.id).values(
            lease_expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))


def test_recovery_fences_stale_writes_and_rolls_back_media(jobs):
    enqueue(jobs)
    old = jobs.claim_next()
    other = IngestionJobService(jobs.sessions)
    with pytest.raises(JobConflict):
        other.complete(old)
    live = jobs.heartbeat(old)
    assert other.recover_expired() == 0
    expire(jobs, live)
    with pytest.raises(JobConflict):
        jobs.heartbeat(live)
    assert other.recover_expired() == 1
    current = other.claim_next()
    assert current.retry_count == 1 and current.worker_id == other.worker_id
    with pytest.raises(JobConflict):
        jobs.complete(live)
    worker = IngestionWorker(jobs, None, "fake")
    with pytest.raises(JobConflict):
        worker._commit_page(live, [{"external_id": "12", "title": "Lost"}], 1, {"page": 2})
    with jobs.sessions() as db:
        assert not db.scalars(select(Entertainment)).all()
    expire(other, current)
    assert jobs.recover_expired() == 1
    exhausted = jobs.get(old.id)
    assert exhausted.status == "failed" and exhausted.error_message == "Worker lease expired"


def test_permanent_and_exhausted_failures(jobs):
    enqueue(jobs)
    failed = asyncio.run(run_once(jobs, lambda request: httpx.Response(401)))
    assert failed.error_message == "TMDB HTTP 401" and failed.retry_count == 0
    assert failed.status == "failed"
    enqueue(jobs, retries=0)
    failed = asyncio.run(run_once(jobs, lambda request: httpx.Response(503)))
    assert failed.status == "failed" and failed.cursor == {}


def test_http_retries_and_rate_limit():
    attempts = []
    elapsed = []

    def handler(request):
        attempts.append(sum(elapsed))
        if len(attempts) == 1:
            raise httpx.ReadTimeout("timeout")
        if len(attempts) == 2:
            return httpx.Response(429, headers={"Retry-After": "10"})
        return httpx.Response(200)

    async def run():
        async with WorkerClient(transport=httpx.MockTransport(handler), retries=2) as client:
            assert (await client.get("https://example.test")).status_code == 200
        async with WorkerClient(transport=httpx.MockTransport(lambda r: httpx.Response(502)),
                                retries=1) as client:
            with pytest.raises(TransientTMDBError):
                await client.get("https://example.test")

    async def sleep(delay):
        elapsed.append(delay)

    # These jitter values reproduce a one-ULP rounding error in the sleep sum.
    with (
        patch("asyncio.sleep", sleep),
        patch("time.monotonic", lambda: sum(elapsed)),
        patch("app.services.providers.tmdb_worker_client.random.uniform",
              side_effect=[0.01, 0.04, 0.25]),
    ):
        asyncio.run(run())
    assert len(attempts) == 3
    assert attempts[2] >= attempts[1] + 10
    assert sum(elapsed[1:3]) >= 10.0 - math.ulp(10.0)
    assert len(elapsed) == 4


def test_heartbeat_and_graceful_stop(jobs):
    job = enqueue(jobs)

    async def run():
        started = asyncio.Event()

        async def stall(request):
            started.set()
            await asyncio.Event().wait()

        async with WorkerClient(transport=httpx.MockTransport(stall)) as client:
            worker = IngestionWorker(jobs, client, "fake", heartbeat_interval=0.05)
            task = asyncio.create_task(worker.run())
            await started.wait()
            while (await asyncio.to_thread(jobs.get, job.id)).version < 2:
                await asyncio.sleep(0.02)
            worker.stop.set()
            await task

    asyncio.run(asyncio.wait_for(run(), 5))
    released = jobs.get(job.id)
    assert released.status == "pending" and released.worker_id is None
    assert released.retry_count == 0 and released.cursor == {}


def test_concurrent_workers(postgres_service):
    jobs = postgres_service
    ids = {enqueue(jobs).id, enqueue(jobs).id}

    async def run():
        barrier = asyncio.Barrier(2)

        async def handler(request):
            if request.url.path.endswith("/1"):
                await barrier.wait()
            return response(request)

        return await asyncio.gather(run_once(jobs, handler),
                                    run_once(IngestionJobService(jobs.sessions), handler))

    results = asyncio.run(asyncio.wait_for(run(), 10))
    assert {result.id for result in results} == ids
    assert all(result.status == "completed" for result in results)
    assert sum(result.items_imported for result in results) == 1
    assert sum(result.items_skipped for result in results) == 1


@pytest.mark.parametrize("params", [{"pages": 501}, {"pages": True}, {"year": 2020},
                                    {"endpoint": "../movie"}, {"pages": 0}])
def test_invalid_discovery(params):
    with pytest.raises(InvalidJob):
        validate("TMDB", MediaType.MOVIE, "discover", params)


def test_recover_after_last_page_before_completion(jobs):
    enqueue(jobs)
    claimed = jobs.claim_next()
    checkpoint = IngestionWorker(jobs, None, "fake")._commit_page(
        claimed, [{"external_id": "42", "title": "Saved"}], 1, {"page": 2, "done": True}
    )
    expire(jobs, checkpoint)

    def unexpected_request(request):
        pytest.fail("Committed final page should not be fetched again")

    done = asyncio.run(run_once(jobs, unexpected_request))
    assert done.status == "completed" and done.retry_count == 1
    assert done.items_discovered == done.items_imported == 1


def test_unsupported_job_type(jobs):
    jobs.create("TMDB", MediaType.SERIES, "unsupported")
    failed = asyncio.run(run_once(jobs, lambda request: pytest.fail("Unexpected request")))
    assert failed.status == "failed" and failed.retry_count == 0
    assert "discover" in failed.error_message


def test_request_concurrency(jobs):
    enqueue(jobs)
    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        if "page" in request.url.params:
            return httpx.Response(200, json={"total_pages": 1,
                                             "results": [{"id": i} for i in range(1, 6)]})
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return response(request)

    async def run():
        async with WorkerClient(transport=httpx.MockTransport(handler)) as client:
            return await IngestionWorker(jobs, client, "fake", concurrency=2).run_once()

    assert asyncio.run(run()).items_imported == 5
    assert peak == 2


def test_popular_movie_revenue_exceeds_int32(jobs):
    # Representative amount for the overflow reported on TMDB 969681.
    revenue = 2_800_000_000
    job = jobs.create("TMDB", MediaType.MOVIE, "discover", {"endpoint": "popular", "pages": 5})

    def handler(request):
        if request.url.path.endswith("/popular"):
            return httpx.Response(200, json={"total_pages": 1, "results": [{"id": 969681}]})
        assert request.url.path.endswith("/movie/969681")
        return httpx.Response(200, json={"id": 969681, "title": "Example", "revenue": revenue})

    done = asyncio.run(run_once(jobs, handler))
    assert done.id == job.id and done.status == "completed"
    assert done.items_imported == 1 and done.retry_count == 0
    assert done.cursor == {"page": 2, "done": True}
    with jobs.sessions() as db:
        assert db.scalar(select(MovieDetails.revenue)) == revenue
