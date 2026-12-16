import asyncio
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import DataError, OperationalError

from app.models.media.entertainment import Entertainment, MediaType
from app.services.ingestion_diagnostics import diagnose
from app.services.ingestion_errors import database_failure
from app.services.ingestion_worker import IngestionWorker
from app.services.providers.tmdb_worker_client import WorkerClient


def database_error(cls, code):
    original = Exception("password=private-value")
    original.pgcode = code
    return cls("INSERT INTO hidden_table", {"api_key": "private-value"}, original)


@pytest.mark.parametrize("code,retry", [
    ("22001", False), ("22003", False), ("22P02", False), ("23505", False),
    ("28P01", False), ("08006", True), ("40001", True), ("40P01", True),
    ("57P03", True), (None, False), ("secret=value", False),
])
def test_safe_database_errors(code, retry):
    error = database_error(OperationalError, code)
    message, actual = database_failure(error)
    assert actual is retry
    assert "private" not in message and "hidden_table" not in message
    assert "secret" not in message
    if code and len(code) == 5:
        assert code in message


def test_automatic_retry_keeps_sanitized_reason(service, caplog):
    job = service.create("TMDB", MediaType.MOVIE, "discover")
    worker = IngestionWorker(service, None, "fake")

    async def attempt():
        with patch.object(worker, "fetch_page", side_effect=database_error(OperationalError, "40001")):
            return await worker.run_once()

    pending = asyncio.run(attempt())
    assert pending.status == "pending" and pending.retry_count == 1
    assert service.get(job.id).error_message == "Page 1: PostgreSQL SQLSTATE 40001: serialization failure"
    assert "private-value" not in caplog.text and "hidden_table" not in caplog.text
    assert service.complete(service.claim_next()).error_message is None


def test_data_failure_does_not_requeue(service, caplog):
    job = service.create("TMDB", MediaType.MOVIE, "discover", {"endpoint": "popular", "pages": 5})
    worker = IngestionWorker(service, None, "fake")

    async def attempt():
        with patch.object(worker, "fetch_page", return_value=(1, 5, [])), patch.object(
            worker.media, "insert_tmdb_batch", side_effect=database_error(DataError, "22001")
        ):
            return await worker.run_once()

    failed = asyncio.run(attempt())
    assert failed.status == "failed" and failed.retry_count == 0
    assert service.get(job.id).error_message == "Page 1: PostgreSQL SQLSTATE 22001: string exceeds column length"
    assert "private-value" not in caplog.text and "hidden_table" not in caplog.text
    assert failed.cursor == {} and failed.items_discovered == 0


def test_read_only_probe_and_atomic_overflow_failure(postgres_service, capsys):
    jobs = postgres_service
    job = jobs.create("TMDB", MediaType.MOVIE, "discover", {"endpoint": "popular", "pages": 5})

    def handler(request):
        if request.url.path.endswith("/popular"):
            return httpx.Response(200, json={"total_pages": 5, "results": [{"id": 42}]})
        return httpx.Response(200, json={
            "id": 42, "title": "Example", "budget": 2_800_000_000,
            "credits": {"cast": [{"id": 12, "name": "Actor", "character": "Role " * 60}]},
        })

    async def run():
        async with WorkerClient(transport=httpx.MockTransport(handler)) as client:
            worker = IngestionWorker(jobs, client, "private-value")
            assert await diagnose(worker, job) == 1
            unchanged = jobs.get(job.id)
            assert unchanged.status == "pending" and unchanged.version == unchanged.retry_count == 0
            return await worker.run_once()

    failed = asyncio.run(run())
    report = capsys.readouterr().out
    assert "TMDB 42 movie_details.budget: PostgreSQL SQLSTATE 22003" in report
    assert "TMDB 42 movie_cast.character: PostgreSQL SQLSTATE 22001" in report
    assert "Role" not in report and "private-value" not in report
    assert failed.status == "failed" and "22003" in failed.error_message
    assert failed.retry_count == 0 and failed.cursor == {}
    with jobs.sessions() as db:
        assert db.scalar(select(Entertainment.id)) is None
