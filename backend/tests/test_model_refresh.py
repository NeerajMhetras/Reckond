"""Exercise real lifecycle builds with bounded waits and deterministic scheduling time."""
import asyncio
from dataclasses import replace
from threading import Event, get_ident, current_thread
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.orm import Session

from app import main
from app.api.routers import recommendation as router
from app.core.config import RefreshSettings, Settings
from app.core.security import create_access_token, Principal
from app.recommendation.generations import user_snapshot
from app.database.dependencies import get_db
from app.models import Entertainment, Rating
from app.models.recommendation_generation import RecommendationTrackingEpoch as Epoch
from app.recommendation import lifecycle as life
from app.recommendation.lifecycle import KINDS, ModelManager, Published, Version
from app.recommendation.refresh import Batch, RefreshCoordinator, Retry
from model_fixtures import advance, database, populate


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.005)


def caught_up(coordinator, kind):
    status = coordinator.status(kind)
    return status["freshness"] in ("current", "empty") and not status["active"]


@pytest.fixture
def seeded(database):
    with Session(database) as db, db.begin():
        populate(db)
    return database


def test_refresh_settings(monkeypatch):
    monkeypatch.setenv("RECOMMENDATION_REFRESH__CONTENT_DEBOUNCE", "4.5")
    assert Settings().RECOMMENDATION_REFRESH.content_debounce == 4.5
    for values in (dict(poll_seconds=0), dict(content_max_delay=-1),
                   dict(retry_initial=6, retry_max=5), dict(collaborative_debounce=float("nan"))):
        with pytest.raises(ValueError):
            RefreshSettings(**values)


@pytest.mark.parametrize("kind,debounce,limit", [("content", 10, 60), ("collaborative", 2, 5)])
def test_continuous_changes_cannot_starve(kind, debounce, limit):
    settings = RefreshSettings()
    batch = Batch(getattr(settings, kind + "_debounce"), getattr(settings, kind + "_max_delay"))
    old = Version(uuid4(), 1)
    batch.observe(old, old, 0)
    assert batch.deadline is None
    for i in range(limit + 3):
        target = replace(old, generation=i+2)
        batch.observe(target, old, 10+i)
        batch.observe(target, old, 10+i+.5)
        assert batch.deadline == 10 + min(i + debounce, limit)
    batch.observe(target, target, 100)
    assert batch.deadline is None


def test_backoff_jitter_and_cap():
    retry = Retry()
    for seconds in (5, 10, 20, 40, 80, 160, 300, 300):
        retry.fail(100, "failure", RefreshSettings(), lambda low, high: low)
        assert retry.retry_at == 100 + seconds * .8


@pytest.mark.asyncio
async def test_startup_api_and_shutdown(seeded, monkeypatch):
    """Block fitting, exercise real auth + scoring via ASGI, then fence the late result."""
    loop_thread = get_ident()
    entered, release = Event(), Event()
    fit = life.content.build_content_model
    queries = []
    publications = []
    publish = ModelManager.publish

    def record_publication(manager, candidate):
        accepted = publish(manager, candidate)
        publications.append((candidate.kind, accepted))
        return accepted

    monkeypatch.setattr(ModelManager, "publish", record_publication)

    def pause(*args, **kwargs):
        assert current_thread().name.startswith("model-build")
        entered.set()
        assert release.wait(8)
        return fit(*args, **kwargs)

    def redis_call():
        assert get_ident() != loop_thread

    def session():
        with Session(seeded) as db:
            def record(*args):
                queries.append((id(db), get_ident()))
            sa.event.listen(db, "do_orm_execute", record)
            yield db

    monkeypatch.setattr(life.content, "build_content_model", pause)
    monkeypatch.setattr(main, "engine", seeded)
    monkeypatch.setattr(main, "check_redis", Mock(side_effect=redis_call))
    monkeypatch.setattr(main, "close_redis", Mock(side_effect=redis_call))
    cache = Mock()
    cache.get.return_value = None
    monkeypatch.setattr(router, "redis_client", cache)
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[get_db] = session
    context = main.lifespan(app)
    await context.__aenter__()
    manager = app.state.recommendation_models
    coordinator = app.state.recommendation_refresh
    try:
        await until(lambda: entered.is_set() and caught_up(coordinator, "collaborative"))
        assert coordinator.status("content")["active"]
        capture = Mock(wraps=manager.capture)
        monkeypatch.setattr(manager, "capture", capture)
        with Session(seeded) as db:
            token = create_access_token(Principal(1, user_snapshot(db, 1).account_revision).claims())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                     headers={"Authorization": f"Bearer {token}"}) as client:
            response = await client.get("/recommendations/for-you")
            assert response.status_code == 200
            assert [row["media"]["id"] for row in response.json()] == [3]
            assert len({db for db, _ in queries}) == 1 and len(queries) >= 3
            assert all(tid != loop_thread for _, tid in queries)
            assert response.headers["X-Recommendation-Cache"] == "bypass"
        capture.assert_called_once_with()
        cache.get.assert_not_called()
        cache.setex.assert_not_called()
    finally:
        stopping = asyncio.create_task(context.__aexit__(None, None, None))
        try:
            await until(lambda: manager.status("content").outcome == "closed")
            assert not stopping.done()
        finally:
            release.set()
            await stopping
    assert publications == [("collaborative", True), ("content", False)]
    assert manager.status("content").outcome == "closed"
    assert manager.capture() == Published()
    assert not manager.build("collaborative")
    assert coordinator.status("content")["last_publication"] is None
    assert all(task.done() for task in coordinator._tasks)
    assert seeded.pool.checkedout() == 0
    main.close_redis.assert_called_once()


@pytest.mark.asyncio
async def test_sources_poll_failure_and_retry(seeded, monkeypatch):
    manager = ModelManager(seeded)
    now = [0]
    refresh = RefreshCoordinator(manager, RefreshSettings(), clock=lambda: now[0],
                                 jitter=lambda low, high: high)
    original = manager.read_generations
    build = Mock(wraps=manager.build)
    monkeypatch.setattr(manager, "build", build)
    refresh.start()
    try:
        await until(lambda: all(caught_up(refresh, k) for k in KINDS))
        assert build.call_count == 2
        advance(seeded, "catalog")
        await refresh._poll()
        assert all(not refresh.status(k)["pending"] for k in KINDS)
        assert build.call_count == 2
        advance(seeded, "content")
        await refresh._poll()
        assert refresh.status("content")["deadline"] == 10
        assert not refresh.status("collaborative")["pending"]
        now[0] = 2
        advance(seeded, "ratings")
        await refresh._poll()
        assert refresh.status("collaborative")["deadline"] == 4
        assert refresh.status("content")["deadline"] == 10
        with monkeypatch.context() as patch:
            patch.setattr(manager, "read_generations", Mock(side_effect=RuntimeError("private")))
            await refresh._poll()
            assert refresh.poll_status()["retry_at"] == 7
            assert refresh.status("content")["deadline"] == 10
        assert manager.read_generations == original
        now[0] = 7
        await refresh._poll()
        await until(lambda: caught_up(refresh, "collaborative"))
        assert refresh.poll_status()["failures"] == 0
        assert build.call_count == 3
        old = manager.capture()
        with monkeypatch.context() as patch:
            patch.setattr(life.content, "build_content_model", Mock(side_effect=RuntimeError("private")))
            for attempt, (instant, due) in enumerate(((10, 15), (15, 25)), 1):
                now[0] = instant
                await refresh._poll()
                await until(lambda: refresh.status("content")["failures"] == attempt)
                assert refresh.status("content")["retry_at"] == due
                assert manager.capture().content is old.content
                assert refresh.status("collaborative")["failures"] == 0
            now[0] = 16
            advance(seeded, "ratings")
            await refresh._poll()
            now[0] = 18
            await refresh._poll()
            await until(lambda: caught_up(refresh, "collaborative"))
            assert refresh.status("content")["failures"] == 2
        now[0] = 25
        await refresh._poll()
        await until(lambda: caught_up(refresh, "content"))
        assert refresh.status("content")["failures"] == 0
        assert refresh.status("content")["last_publication"] == 25
        assert build.call_count == 7
    finally:
        await refresh.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("rotate", [False, True])
async def test_updates_while_building(seeded, monkeypatch, rotate):
    manager = ModelManager(seeded)
    entered, release = Event(), Event()
    fit = life.content.build_content_model
    builds = []

    def paused(*args, **kwargs):
        builds.append(1)
        entered.set()
        assert release.wait(8)
        return fit(*args, **kwargs)

    monkeypatch.setattr(life.content, "build_content_model", paused)
    now = [1]
    refresh = RefreshCoordinator(manager, RefreshSettings(), clock=lambda: now[0])
    refresh.start()
    try:
        await until(lambda: entered.is_set() and caught_up(refresh, "collaborative"))
        for _ in range(5):
            advance(seeded, "content")
            await refresh._poll()
        assert len(builds) == 1
        assert refresh.status("content")["active"] and refresh.status("content")["pending"]
        assert refresh.status("content")["deadline"] == 11
        if rotate:
            epoch = uuid4()
            with seeded.begin() as conn:
                conn.execute(sa.update(Epoch).values(epoch=epoch))
            await refresh._poll()
            await until(lambda: caught_up(refresh, "collaborative"))
            assert manager.capture().epoch == epoch
            assert manager.capture().content is None
        release.set()
        if not rotate:
            await until(lambda: not refresh.status("content")["active"])
            assert manager.capture().content.version.generation == 1
            assert refresh.status("content")["lag"] == 5
            now[0] = 11
            await refresh._poll()
        await until(lambda: caught_up(refresh, "content"))
        assert len(builds) == 2
        assert manager.capture().content.version.generation == 6
        if rotate:
            assert manager.capture().epoch == epoch
    finally:
        release.set()
        await refresh.shutdown()


@pytest.mark.asyncio
async def test_empty_is_current_and_polling_runs_during_builds(database, monkeypatch):
    manager = ModelManager(database)
    entered, release = Event(), Event()
    count = {k: 0 for k in KINDS}
    original = manager.build
    polls = []
    read = manager.read_generations

    def poll():
        assert current_thread().name.startswith("model-poll")
        polls.append(1)
        return read()

    def build(kind):
        count[kind] += 1
        if sum(count.values()) == 2:
            entered.set()
        assert release.wait(8)
        return original(kind)

    monkeypatch.setattr(manager, "read_generations", poll)
    monkeypatch.setattr(manager, "build", build)
    refresh = RefreshCoordinator(manager, RefreshSettings(poll_seconds=.02))
    refresh.start()
    try:
        await until(lambda: entered.is_set() and len(polls) >= 4)
        assert count == dict(content=1, collaborative=1)
        assert all(refresh.status(k)["active"] for k in KINDS)
        release.set()
        await until(lambda: all(caught_up(refresh, k) for k in KINDS))
        prior = len(polls)
        await until(lambda: len(polls) > prior)
        assert all(refresh.status(k)["freshness"] == "empty" for k in KINDS)
        assert count == dict(content=1, collaborative=1)
    finally:
        release.set()
        await refresh.shutdown()


@pytest.mark.asyncio
async def test_postgresql_automatic_publication(postgres_service):
    sessions = postgres_service.sessions
    manager = ModelManager(sessions.kw["bind"])
    refresh = RefreshCoordinator(manager, RefreshSettings(poll_seconds=.03, content_debounce=0,
                                                         collaborative_debounce=0))

    def seed():
        with sessions.begin() as db:
            populate(db)

    def mutate(statement):
        with sessions.begin() as db:
            db.execute(statement)

    refresh.start()
    try:
        await until(lambda: all(caught_up(refresh, k) for k in KINDS))
        await asyncio.to_thread(seed)
        await until(lambda: all(refresh.status(k)["published"] == 2 for k in KINDS))
        initial = manager.capture()
        await asyncio.to_thread(mutate, sa.update(Entertainment).where(Entertainment.id == 1)
                                 .values(title="Quasar"))
        await until(lambda: refresh.status("content")["published"] == 3)
        assert "quasar" in manager.capture().content.model.vectorizer.vocabulary_
        assert manager.capture().collaborative is initial.collaborative
        await asyncio.to_thread(mutate, sa.update(Rating).where(Rating.user_id == 1,
                                Rating.entertainment_id == 1).values(rating=6))
        await until(lambda: refresh.status("collaborative")["published"] == 3)
        assert manager.capture().collaborative.model.user_ratings[1][1] == 6
        assert manager.capture().content.version.generation == 3
    finally:
        await refresh.shutdown()
    assert sessions.kw["bind"].pool.checkedout() == 0


@pytest.mark.asyncio
async def test_validation_gap_schedules_without_another_poll(seeded, monkeypatch):
    manager = ModelManager(seeded)
    fit = life.content.build_content_model
    versions = []
    publish = manager.publish

    def watch(candidate):
        if candidate.kind == "content":
            versions.append(candidate.version.generation)
        return publish(candidate)

    def change_during_fit(*args, **kwargs):
        if not versions:
            advance(seeded, "content")
        return fit(*args, **kwargs)

    monkeypatch.setattr(manager, "publish", watch)
    monkeypatch.setattr(life.content, "build_content_model", change_during_fit)
    read = Mock(wraps=manager.read_generations)
    monkeypatch.setattr(manager, "read_generations", read)
    refresh = RefreshCoordinator(manager, RefreshSettings(poll_seconds=60, content_debounce=.02))
    refresh.start()
    try:
        await until(lambda: refresh.status("content")["published"] == 2)
        assert versions == [1, 2]
        read.assert_called_once()
    finally:
        await refresh.shutdown()


@pytest.mark.asyncio
async def test_automatic_recovery_and_hybrid_route(seeded, monkeypatch):
    monkeypatch.setattr(main, "engine", seeded)
    monkeypatch.setattr(main, "check_redis", Mock())
    monkeypatch.setattr(main, "close_redis", Mock())
    monkeypatch.setattr(main.settings, "RECOMMENDATION_REFRESH",
                        RefreshSettings(poll_seconds=60, retry_initial=.02))
    read = ModelManager.read_generations
    fit = life.content.build_content_model
    attempts = []

    def flaky_poll(manager):
        attempts.append("poll")
        if attempts.count("poll") == 1:
            raise ConnectionError
        return read(manager)

    def flaky_build(*args, **kwargs):
        attempts.append("fit")
        if attempts.count("fit") == 1:
            raise ValueError("transient")
        return fit(*args, **kwargs)

    monkeypatch.setattr(ModelManager, "read_generations", flaky_poll)
    monkeypatch.setattr(life.content, "build_content_model", flaky_build)
    cache = Mock()
    cache.get.return_value = None
    monkeypatch.setattr(router, "redis_client", cache)
    app = FastAPI()
    app.include_router(router.router)

    def session():
        with Session(seeded) as db:
            yield db

    app.dependency_overrides[get_db] = session
    async with main.lifespan(app):
        coordinator = app.state.recommendation_refresh
        await until(lambda: all(caught_up(coordinator, k) for k in KINDS))
        assert attempts == ["poll", "poll", "fit", "fit"]
        assert coordinator.poll_status()["failures"] == 0
        assert coordinator.status("content")["failures"] == 0
        manager = app.state.recommendation_models
        capture = Mock(wraps=manager.capture)
        monkeypatch.setattr(manager, "capture", capture)
        with Session(seeded) as db:
            token = create_access_token(Principal(1, user_snapshot(db, 1).account_revision).claims())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": f"Bearer {token}"}) as client:
            response = await client.get("/recommendations/for-you")
            assert response.status_code == 200
            assert [row["media"]["id"] for row in response.json()] == [3, 5, 4]
            capture.assert_called_once_with()
            assert response.headers["X-Recommendation-Cache"] == "miss"
            cache.get.return_value = cache.setex.call_args.args[2]
            hit = await client.get("/recommendations/for-you")
            assert hit.json() == response.json()
            assert hit.headers["X-Recommendation-Cache"] == "hit"
        assert capture.call_count == 2
        cache.setex.assert_called_once()
        assert cache.setex.call_args.args[0].startswith("recommendations:v2:")
    assert manager.capture() == Published()
    assert not manager.build("collaborative")
    main.close_redis.assert_called_once()
