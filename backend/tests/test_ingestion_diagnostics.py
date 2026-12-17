import asyncio
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import Text, create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.exc import DataError, OperationalError

from app.models.media.common.person import Person
from app.models.media.entertainment import Entertainment, MediaType
from app.models.media.movie.cast import MovieCast
from app.models.media.movie.crew import MovieCrew
from app.models.media.movie.movie import MovieDetails
from app.models.media.series.cast import SeriesCast
from app.models.media.series.series import SeriesDetails
from app.services.bulk_media_service import BulkMediaService
from app.services.ingestion_diagnostics import _fields, diagnose
from app.services.ingestion_errors import database_failure
from app.services.ingestion_worker import IngestionWorker
from app.services.providers.tmdb import TMDBProvider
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
    assert "movie_cast.character" not in report
    assert "Role" not in report and "private-value" not in report
    assert failed.status == "failed" and "22003" in failed.error_message
    assert failed.retry_count == 0 and failed.cursor == {}
    with jobs.sessions() as db:
        assert db.scalar(select(Entertainment.id)) is None


def test_late_string_overflow_rolls_back_entire_page(postgres_service, capsys):
    jobs = postgres_service
    job = jobs.create("TMDB", MediaType.MOVIE, "discover", {
        "endpoint": "discover", "start_date": "2007-01-01", "end_date": "2007-12-31",
        "sort_by": "popularity.desc", "pages": 15,
    })
    worker = IngestionWorker(jobs, None, "fake")
    items = [
        {"external_id": "41", "title": "First", "cast": [
            {"external_id": 12, "name": "Actor", "character": "Lead"},
        ]},
        {"external_id": "42", "title": "Second", "crew": [
            {"external_id": 13, "name": "Director", "job": "界" * 101},
        ]},
    ]

    async def run():
        with patch.object(worker, "fetch_page", return_value=(2, 15, items)):
            assert await diagnose(worker, job) == 1
            return await worker.run_once()

    asyncio.run(run())
    report = capsys.readouterr().out
    assert "TMDB 42 movie_crew.job: PostgreSQL SQLSTATE 22001" in report
    assert "101 characters, installed type VARCHAR(100)" in report
    assert "界" not in report
    failed = jobs.get(job.id)
    assert failed.status == "failed" and "22001" in failed.error_message
    assert failed.retry_count == 0 and failed.cursor == {} and failed.reported_pages is None
    assert failed.items_discovered == failed.items_imported == failed.items_skipped == 0
    assert failed.worker_id is None and failed.lease_expires_at is None
    with jobs.sessions() as db:
        for model in (Entertainment, MovieDetails, Person, MovieCast, MovieCrew):
            assert db.scalar(select(model.id)) is None


cast_cases = pytest.mark.parametrize("media, model", [
    (MediaType.MOVIE, MovieCast),
    (MediaType.SERIES, SeriesCast),
])
ROLES = ["界" * 300, "B" * 270, None, "", "A" * 255 + " "]


def cast_payload():
    return {
        "id": 42, "title": "Example", "name": "Example",
        "credits": {"cast": [
            {"id": i + 10, "name": f"Actor {i}", "character": role, "order": i}
            for i, role in enumerate(ROLES)
        ]},
    }


@cast_cases
def test_cast_role_normalization_and_bulk_import(media, model):
    provider = TMDBProvider("fake")
    normalize = (provider._normalize_movie_details if media == MediaType.MOVIE
                 else provider._normalize_series_details)
    item = normalize(cast_payload())
    assert [row["character"] for row in item["cast"]] == ROLES
    assert isinstance(model.character.type, Text) and model.character.nullable
    fields = _fields([item], media)[model.__table__]
    assert [v for _, key, v in fields if key == "character"] == [r for r in ROLES if r is not None]

    engine = create_engine("sqlite://")
    details = MovieDetails if media == MediaType.MOVIE else SeriesDetails
    for entity in (Entertainment, Person, details, model):
        entity.__table__.create(engine)
    service = BulkMediaService()
    with Session(engine) as db, db.begin():
        assert service.insert_tmdb_batch(db, [item], media) == {"42"}
        assert service.insert_tmdb_batch(db, [item], media) == set()
    with Session(engine) as db:
        assert db.scalars(select(model.character).order_by(model.cast_order)).all() == ROLES


@cast_cases
def test_cast_diagnosis_and_ingestion(postgres_service, media, model):
    jobs = postgres_service

    def handler(request):
        if request.url.path.endswith("/popular"):
            return httpx.Response(200, json={"total_pages": 1, "results": [{"id": 42}]})
        return httpx.Response(200, json=cast_payload())

    async def run():
        async with WorkerClient(transport=httpx.MockTransport(handler)) as client:
            worker = IngestionWorker(jobs, client, "fake")
            for imported in (1, 0):
                job = jobs.create("TMDB", media, "discover", {"endpoint": "popular"})
                if imported:
                    assert await diagnose(worker, job) == 0
                result = await worker.run_once()
                assert result.status == "completed"
                assert result.cursor == {"page": 2, "done": True}
                assert result.items_imported == imported
                assert result.items_skipped == 1 - imported

    asyncio.run(run())
    with jobs.sessions() as db:
        assert db.scalars(select(model.character).order_by(model.cast_order)).all() == ROLES
