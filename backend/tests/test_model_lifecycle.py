"""Deterministic build/publication interleavings. SQLite versions are advanced explicitly."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from threading import Event
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Entertainment, Rating, User
from app.models.media.entertainment import MediaType
from app.models.recommendation_generation import RecommendationGeneration as Counter
from app.models.recommendation_generation import RecommendationTrackingEpoch as Epoch
from app.recommendation import lifecycle as life, recommender
from app.recommendation.generations import global_snapshot
from app.recommendation.lifecycle import ModelManager, Published, Version, build_candidate


@pytest.fixture
def database(tmp_path, seed_tracking):
    engine = sa.create_engine(f"sqlite:///{tmp_path}/models.db")
    metadata = Entertainment.metadata
    metadata.create_all(engine, tables=[t for t in metadata.tables.values()
                                       if not t.name.startswith(("ingestion_", "backfill_"))])
    seed_tracking(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def populate(db):
    for uid in range(1, 6):
        db.add(User(id=uid, username=f"user{uid}", email=f"{uid}@example.org", password_hash="x"))
    for mid, title in enumerate(["Cosmos", "Forest", "Cosmos", "Forest", "Cosmos Forest"], 1):
        db.add(Entertainment(id=mid, title=title, media_type=MediaType.MOVIE))
    db.flush()
    for uid in range(1, 5):
        for mid, score in [(1, 10), (2, 1), (3, 9)]:
            if uid != 1 or mid != 3:
                db.add(Rating(user_id=uid, entertainment_id=mid, rating=score))


@pytest.fixture
def ready(database):
    with Session(database) as db, db.begin():
        populate(db)
    manager = ModelManager(database)
    manager.initialize()
    assert manager.capture().content.model and manager.capture().collaborative.model
    return manager


def advance(engine, source):
    with engine.begin() as connection:
        connection.execute(sa.update(Counter).where(Counter.name == source)
                           .values(generation=Counter.generation + 1))


def score(engine, state, uid=1):
    observed = []
    with Session(engine) as db:
        result = recommender.recommend_for_user(db, uid, state=state, observe=observed.append)
    info, = observed
    return result, info


def test_reference_hybrid_and_reader_lifetime(database, ready, monkeypatch):
    state = ready.capture()
    # Only item 3 has three common raters and positive collaborative similarity.
    # Raw content scores are proportional to 1, (1 - .8) / sqrt(2), -.8.
    original = recommender.get_content_scores

    def while_scoring(*args):
        advance(database, "ratings")
        assert ready.build("collaborative")
        return original(*args)

    used = []
    collaborative = recommender.get_collaborative_recommendations

    def track(**kwargs):
        used.append(kwargs["model"])
        return collaborative(**kwargs)

    monkeypatch.setattr(recommender, "get_content_scores", while_scoring)
    monkeypatch.setattr(recommender, "get_collaborative_recommendations", track)
    results, info = score(database, state)
    assert [row["media"]["id"] for row in results] == [3, 5, 4]
    assert [row["score"] for row in results] == pytest.approx([1, .7 * (.8 + .2 / 2**.5) / 1.8, 0])
    assert info.fallback is None and info.collaborative == "current"
    assert used[0] is state.collaborative.model
    assert ready.capture().collaborative is not state.collaborative
    assert ready.capture().content is state.content
    with pytest.raises(FrozenInstanceError):
        state.content = None
    with pytest.raises(TypeError):
        state.collaborative.model.user_ratings[1][1] = 2
    with pytest.raises(ValueError):
        state.content.model.tfidf_matrix.data[0] = 1


def test_build_interleaving_and_source_attribution(database, ready, monkeypatch):
    old = ready.capture()
    advance(database, "content")
    entered, release = Event(), Event()
    construct = life.content.build_content_model

    def paused(*args, **kwargs):
        assert database.pool.checkedout() == 0
        entered.set()
        assert release.wait(5)
        return construct(*args, **kwargs)

    monkeypatch.setattr(life.content, "build_content_model", paused)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(ready.build, "content")
        try:
            assert entered.wait(5) and ready.status("content").running
            assert ready.capture() is old
            assert not ready.build("content")
            advance(database, "content")
            advance(database, "ratings")
            assert ready.build("collaborative")
            partial = ready.capture()
            assert partial.content is old.content
            assert partial.collaborative.version.generation == 2
        finally:
            release.set()
        assert future.result(timeout=5)
    published = ready.capture()
    assert published.collaborative is partial.collaborative
    assert published.content.version.generation == 2
    assert ready.status("content").observed.generation == 3
    assert not ready.status("content").running
    assert not ready.publish(old.content)
    assert ready.capture() is published
    assert score(database, published)[1].content == "stale"
    assert ready.build("content")
    assert ready.capture().content.version.generation == 3
    assert old.content.version.generation == 1


def test_rotation_rejects_old_epoch_and_clears_other_slot(database, ready):
    previous = ready.capture()
    advance(database, "content")
    assert ready.build("content")
    old = ready.capture()
    epoch = uuid4()
    with database.begin() as conn:
        conn.execute(sa.update(Epoch).values(epoch=epoch))
        conn.execute(sa.update(Counter).values(generation=1))
    assert not ready.publish(previous.collaborative)
    assert ready.status("collaborative").outcome == "epoch_mismatch"
    assert score(database, old)[1].content == "epoch_mismatch"
    assert ready.build("content")
    assert ready.capture().content.version == Version(epoch, 1)
    assert ready.capture().collaborative is None
    assert not ready.publish(old.content)
    assert ready.build("collaborative")


@pytest.mark.parametrize("reason", ["missing", "stale", "future", "epoch_mismatch", "empty"])
@pytest.mark.parametrize("kind", life.KINDS)
def test_degraded_is_not_cold_start(database, ready, reason, kind, monkeypatch):
    state = ready.capture()
    current = getattr(state, kind)
    version = current.version
    if reason == "missing":
        candidate = None
    elif reason == "empty":
        candidate = replace(current, model=None)
    else:
        candidate = replace(current, version={"future": Version(version.epoch, 2),
                                             "epoch_mismatch": Version(uuid4(), 1),
                                             "stale": Version(version.epoch, 0)}[reason])
    invalid = replace(state, **{kind: candidate})
    monkeypatch.setattr(recommender, "get_collaborative_recommendations",
                        lambda **kw: pytest.fail("unsafe scoring"))
    rows, info = score(database, invalid)
    assert info.fallback == "degraded" and getattr(info, kind) == reason
    assert [row["media"]["id"] for row in rows] == [3]
    assert score(database, invalid, 5)[1].fallback == "cold_start"
    if reason == "future":
        assert not ready.publish(candidate)


def test_empty_and_failure_cleanup(database, monkeypatch):
    manager = ModelManager(database)
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise RuntimeError("do not retain credentials or exception frames")

        patch.setattr(life, "load_media_for_features", fail)
        assert not manager.build("content")
        assert manager.capture() == Published()
        assert manager.status("content").error == "RuntimeError"
        assert database.pool.checkedout() == 0
    manager.initialize()
    assert manager.capture().content.model is manager.capture().collaborative.model is None
    assert score(database, manager.capture())[0] == []
    with Session(database) as db, db.begin():
        db.add(Entertainment(title="the", media_type=MediaType.MOVIE))
    advance(database, "content")
    assert manager.build("content")
    assert manager.capture().content.model is None
    assert manager.status("content").error is None


def test_failed_rebuild_retains_old_state(database, ready, monkeypatch):
    old = ready.capture()
    advance(database, "ratings")

    def fail(rows):
        assert database.pool.checkedout() == 0
        raise ValueError("bad fit")

    monkeypatch.setattr(life.cf, "build_collaborative_model", fail)
    assert not ready.build("collaborative")
    assert ready.capture() is old
    assert ready.status("collaborative").error == "ValueError"
    assert score(database, old)[1].fallback == "degraded"
    assert database.pool.checkedout() == 0


def test_shutdown_during_validation(database, ready, monkeypatch):
    advance(database, "content")
    candidate = build_candidate(database, "content")
    old = ready.capture()
    entered, release = Event(), Event()

    def pause(db):
        snapshot = global_snapshot(db)
        entered.set()
        assert release.wait(5)
        return snapshot

    monkeypatch.setattr(life, "global_snapshot", pause)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(ready.publish, candidate)
        try:
            assert entered.wait(5)
            ready.shutdown()
            assert ready.capture() == Published()
        finally:
            release.set()
        assert not future.result(timeout=5)
    assert not ready.build("content") and old.content.model
    assert database.pool.checkedout() == 0


@pytest.mark.parametrize("kind", life.KINDS)
def test_postgresql_snapshot_during_write(postgres_service, kind, monkeypatch):
    sessions = postgres_service.sessions
    engine = sessions.kw["bind"]
    with sessions.begin() as db:
        populate(db)
    with sessions() as db:
        initial = global_snapshot(db)
    seen = []

    def write_after_version(reader):
        snapshot = global_snapshot(reader)
        assert reader.scalar(sa.text("SHOW transaction_isolation")) == "repeatable read"
        assert reader.scalar(sa.text("SHOW transaction_read_only")) == "on"
        with sessions.begin() as writer:
            writer.execute(sa.update(Entertainment).where(Entertainment.id == 1).values(title="Quasar"))
            writer.execute(sa.update(Rating).where(Rating.user_id == 1, Rating.entertainment_id == 1)
                           .values(rating=6))
        seen.append(snapshot)
        return snapshot

    with monkeypatch.context() as patch:
        patch.setattr(life, "global_snapshot", write_after_version)
        candidate = build_candidate(engine, kind)
    assert seen == [initial]
    assert candidate.version == Version.from_snapshot(initial, kind)
    if kind == "content":
        assert "quasar" not in candidate.model.vectorizer.vocabulary_
    else:
        assert candidate.model.user_ratings[1][1] == 10
    manager = ModelManager(engine)
    assert manager.publish(candidate)
    assert manager.status(kind).observed.generation == candidate.version.generation + 1
    assert manager.build(kind)
    new = getattr(manager.capture(), kind)
    if kind == "content":
        assert "quasar" in new.model.vectorizer.vocabulary_
    else:
        assert new.model.user_ratings[1][1] == 6
    assert engine.pool.checkedout() == 0


def test_delayed_validation_cannot_restore_obsolete_epoch(database, ready, monkeypatch):
    advance(database, "content")
    old = build_candidate(database, "content")
    entered, release = Event(), Event()
    from contextlib import contextmanager

    session = life.input_session

    @contextmanager
    def delayed(engine):
        with session(engine) as db:
            yield db
        entered.set()
        assert release.wait(5)

    with ThreadPoolExecutor(1) as pool:
        try:
            with monkeypatch.context() as patch:
                patch.setattr(life, "input_session", delayed)
                future = pool.submit(ready.publish, old)
                assert entered.wait(5)
            with database.begin() as conn:
                conn.execute(sa.update(Epoch).values(epoch=uuid4()))
            assert ready.build("collaborative")
            replacement = ready.capture()
        finally:
            release.set()
        assert not future.result(timeout=5)
    assert ready.capture() is replacement and replacement.content is None


@pytest.mark.asyncio
async def test_api_owns_manager_and_captures_once_on_miss(database, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi import FastAPI
    from app import main
    from app.api.routers import recommendation as router

    with Session(database) as db, db.begin():
        populate(db)
    monkeypatch.setattr(main, "engine", database)
    monkeypatch.setattr(main, "check_redis", Mock())
    monkeypatch.setattr(main, "close_redis", Mock())
    cache = Mock()
    cache.get.return_value = None
    monkeypatch.setattr(router, "cache", cache)
    app = FastAPI()
    async with main.lifespan(app):
        manager = app.state.recommendation_models
        capture = Mock(wraps=manager.capture)
        monkeypatch.setattr(manager, "capture", capture)
        with Session(database) as db:
            args = SimpleNamespace(app=app), SimpleNamespace(id=1), db
            results = await router.get_for_you(*args)
            assert len(results) == 3
            cache.get.return_value = results
            assert await router.get_for_you(*args) == results
        capture.assert_called_once_with()
        cache.set.assert_called_once()
        assert cache.set.call_args.args[0] == "recommendations:v1:user:1"
    assert manager.capture() == Published()
    assert not manager.build("collaborative")
    main.close_redis.assert_called_once()
