"""No configured Redis or application database is accessed."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, fields, replace
from hashlib import sha256
import json
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
import pytest
import redis
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import Principal, create_access_token, get_current_user, get_principal
from app.models import Entertainment, Rating, User
from app.models.recommendation_generation import (
    RecommendationGeneration as Counter, RecommendationTrackingEpoch as Epoch,
    RecommendationUserGeneration as Account,
)
from app.recommendation import recommender
from app.recommendation.cache import CacheIdentity, decode, policy
from app.recommendation.generations import request_snapshot, user_snapshot
from app.recommendation.lifecycle import ModelManager, Published
from app.recommendation.request import recommendations
from app.services import user_service
from model_fixtures import advance, database, populate


class FakeRedis:
    def __init__(self):
        self.data = {"recommendations:v1:user:1": "obsolete"}
        self.reads = []
        self.writes = []

    def get(self, key):
        assert key.startswith("recommendations:v2:")
        self.reads.append(key)
        return self.data.get(key)

    def setex(self, key, ttl, value):
        assert ttl == settings.RECOMMENDATION_CACHE_TTL
        self.writes.append(key)
        self.data[key] = value
        return True


def principal(engine, uid=1):
    with Session(engine) as db:
        return Principal(uid, user_snapshot(db, uid).account_revision)


def serve(engine, who, state, cache):
    with Session(engine) as db:
        rows, info = recommendations(db, who, state, cache)
        assert not db.in_transaction()
        return jsonable_encoder(rows), info


def setup_models(engine):
    with Session(engine) as db, db.begin():
        populate(db)
    manager = ModelManager(engine)
    manager.initialize()
    assert manager.capture().content.model and manager.capture().collaborative.model
    return manager


@pytest.fixture
def manager(database):
    return setup_models(database)


def test_identity_is_frozen_and_canonical(database, manager):
    with Session(database) as db:
        snapshot, rated = request_snapshot(db, 1)
    state = manager.capture()
    identity = policy(snapshot, rated, state).identity
    assert identity.content_model == snapshot.generations.content_generation
    assert identity.collaborative_model == snapshot.generations.ratings_generation
    assert identity.epoch == snapshot.generations.epoch
    assert identity.account_revision == snapshot.user.account_revision
    key = identity.key()
    assert key == CacheIdentity(**dict(reversed(list(vars(identity).items())))).key()
    assert key.startswith("recommendations:v2:")
    with pytest.raises(FrozenInstanceError):
        identity.limit = 5
    for field in fields(identity):
        value = getattr(identity, field.name)
        changed = uuid4() if isinstance(value, UUID) else value + ("x" if isinstance(value, str) else 1)
        assert replace(identity, **{field.name: changed}).key() != key
    assert replace(identity, preference=12, catalog=3).key() != replace(identity, preference=1, catalog=23).key()


def test_hybrid_equivalence_hit_and_connection_return(database, manager):
    who, state = principal(database), manager.capture()
    with Session(database) as db:
        expected = jsonable_encoder(recommender.recommend_for_user(db, 1, state=state))

    class Probe(FakeRedis):
        def setex(self, *args):
            assert database.pool.checkedout() == 0
            return super().setex(*args)

    cache = Probe()
    rows, info = serve(database, who, state, cache)
    assert rows == expected and info.outcome == "miss" and info.mode == "hybrid"
    again, info = serve(database, who, state, cache)
    assert again == rows and info.outcome == "hit"
    assert cache.reads == cache.writes * 2
    assert database.pool.checkedout() == 0


def test_cold_start_ignores_models_but_tracks_ratings_catalog_and_preferences(database, manager):
    who = principal(database, 5)
    cache = FakeRedis()
    rows, info = serve(database, who, Published(), cache)
    assert info.mode == "cold_start" and info.outcome == "miss" and rows
    advance(database, "content")
    assert manager.build("content")
    assert serve(database, who, manager.capture(), cache)[1].outcome == "hit"
    for source in ("catalog", "ratings"):
        advance(database, source)
        assert serve(database, who, Published(), cache)[1].outcome == "miss"
    with database.begin() as conn:
        conn.execute(sa.update(Account).where(Account.user_id == 5).values(preference_generation=2))
    assert serve(database, who, Published(), cache)[1].outcome == "miss"
    assert len(set(cache.writes)) == 4


@pytest.mark.parametrize("kind", ["content", "collaborative"])
@pytest.mark.parametrize("reason", ["stale", "future", "epoch_mismatch", "missing", "empty"])
def test_incompatible_models_never_reuse_current_cache(database, manager, kind, reason):
    who, state, cache = principal(database), manager.capture(), FakeRedis()
    serve(database, who, state, cache)
    candidate = getattr(state, kind)
    v = candidate.version
    incompatible = {
        "missing": None, "empty": replace(candidate, model=None),
        "stale": replace(candidate, version=replace(v, generation=0)),
        "future": replace(candidate, version=replace(v, generation=2)),
        "epoch_mismatch": replace(candidate, version=replace(v, epoch=uuid4())),
    }[reason]
    rows, info = serve(database, who, replace(state, **{kind: incompatible}), cache)
    assert info.outcome == "bypass" and info.reason == "degraded"
    assert getattr(info, kind) == reason
    assert [r["media"]["id"] for r in rows] == [3]
    assert len(cache.reads) == len(cache.writes) == 1


def test_independent_managers_and_epoch_rotation(database, manager):
    other = ModelManager(database)
    other.initialize()
    who, cache = principal(database), FakeRedis()
    serve(database, who, manager.capture(), cache)
    assert serve(database, who, other.capture(), cache)[1].outcome == "hit"
    advance(database, "ratings")
    assert manager.build("collaborative")
    assert serve(database, who, manager.capture(), cache)[1].outcome == "miss"
    assert serve(database, who, other.capture(), cache)[1].outcome == "bypass"
    with database.begin() as conn:
        conn.execute(sa.update(Epoch).values(epoch=uuid4()))
    assert serve(database, who, manager.capture(), cache)[1].content == "epoch_mismatch"
    other.initialize()
    assert serve(database, who, other.capture(), cache)[1].outcome == "miss"
    assert len(set(cache.writes)) == 3


def test_authentication_includes_incarnation_and_rejects_reused_id(database, manager):
    with Session(database) as db, db.begin():
        db.get(User, 5).password_hash = user_service.hash_password("example")
    form = SimpleNamespace(username="5@example.org", password="example")
    with Session(database) as db:
        tokens = user_service.login_user(db, form)
        assert not db.in_transaction()
        access = user_service.refresh_access_token(tokens["refresh_token"], db)["access_token"]
        old = get_principal(access)
        assert old == get_principal(tokens["access_token"])
        assert get_current_user(old, db).id == 5
    with pytest.raises(HTTPException):
        get_principal(create_access_token({"sub": "5"}))
    cache = FakeRedis()
    serve(database, old, manager.capture(), cache)
    with database.begin() as conn:
        conn.execute(sa.delete(Account).where(Account.user_id == 5))
        conn.execute(sa.delete(User).where(User.id == 5))
    with pytest.raises(HTTPException) as deleted:
        serve(database, old, manager.capture(), cache)
    assert deleted.value.status_code == 401
    with Session(database) as db, db.begin():
        db.add(User(id=5, username="other", email=form.username, password_hash="x"))
        db.add(Account(user_id=5, account_revision=uuid4(), preference_generation=1))
    with Session(database) as db:
        with pytest.raises(HTTPException):
            user_service.refresh_access_token(tokens["refresh_token"], db)
        with pytest.raises(HTTPException):
            get_current_user(old, db)
    with pytest.raises(HTTPException):
        serve(database, old, manager.capture(), cache)
    assert len(cache.reads) == 1
    assert serve(database, principal(database, 5), manager.capture(), cache)[1].outcome == "miss"
    assert len(set(cache.writes)) == 2


def test_redis_failures_and_recovery(database, manager, monkeypatch, caplog):
    cache = FakeRedis()
    who, state = principal(database), manager.capture()

    def fail(*args):
        raise redis.TimeoutError("private-cache-url")

    for method, outcome in (("get", "read_failure"), ("setex", "write_failure")):
        with monkeypatch.context() as patch:
            patch.setattr(cache, method, fail)
            rows, info = serve(database, who, state, cache)
            assert rows and info.outcome == outcome
            assert not cache.writes and database.pool.checkedout() == 0
    assert "private-cache-url" not in caplog.text
    assert serve(database, who, state, cache)[1].outcome == "miss"
    assert serve(database, who, state, cache)[1].outcome == "hit"


def test_corrupt_misbound_and_invalid_payloads_are_not_served(database, manager):
    who, state, cache = principal(database), manager.capture(), FakeRedis()
    expected, _ = serve(database, who, state, cache)
    key, = cache.writes
    valid = cache.data[key]

    def pack(value):
        body = json.dumps(value)
        return sha256((key + body).encode()).hexdigest() + ":" + body

    wrong = dict(expected[0], media=dict(expected[0]["media"], details={"wrong": "shape"}))
    for bad in ("[]", "broken", valid[:-1], b"\xff", pack({}), pack([wrong]),
                pack([expected[0]] * 2), pack([dict(expected[0], score="9")]),
                pack([dict(expected[0], score=float("nan"))])):
        cache.data[key] = bad
        actual, info = serve(database, who, state, cache)
        assert actual == expected and info.outcome == "invalid"
    with pytest.raises(ValueError):
        decode(key + "wrong", valid)
    assert serve(database, who, state, cache)[1].outcome == "hit"


def test_no_publication_on_partial_result_or_exception(database, manager, monkeypatch):
    who, state, cache = principal(database), manager.capture(), FakeRedis()
    monkeypatch.setattr(recommender, "load_recommendation_media", lambda *_: {})
    rows, info = serve(database, who, state, cache)
    assert not rows and info.reason == "incomplete" and not cache.writes

    def fail(*args):
        raise RuntimeError("scoring failed")

    monkeypatch.setattr(recommender, "get_content_scores", fail)
    with pytest.raises(RuntimeError):
        serve(database, who, state, cache)
    assert not cache.writes and database.pool.checkedout() == 0


def test_concurrent_misses_for_same_key(database, manager):
    barrier = Barrier(2, timeout=5)

    class Simultaneous(FakeRedis):
        def get(self, key):
            result = super().get(key)
            barrier.wait()
            return result

    cache = Simultaneous()
    args = database, principal(database), manager.capture(), cache
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: serve(*args), range(2)))
    assert results[0] == results[1]
    assert len(cache.writes) == 2 and len(set(cache.writes)) == 1


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
@pytest.mark.parametrize("mutation", ["rating", "catalog", "log"])
def test_inflight_snapshot_and_publication(request, backend, mutation, monkeypatch):
    if backend == "postgresql":
        engine = request.getfixturevalue("postgres_service").sessions.kw["bind"]
    else:
        engine = request.getfixturevalue("database")
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    manager = setup_models(engine)
    who, state, cache = principal(engine), manager.capture(), FakeRedis()
    with Session(engine) as db:
        expected = jsonable_encoder(recommender.recommend_for_user(db, 1, state=state))
    entered, resume = Barrier(2, timeout=10), Barrier(2, timeout=10)
    score = recommender.get_content_scores

    def hold(*args):
        entered.wait()
        resume.wait()
        return score(*args)

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(recommender, "get_content_scores", hold)
        future = pool.submit(serve, engine, who, state, cache)
        entered.wait()
        try:
            with engine.begin() as writer:
                if mutation == "rating":
                    writer.exec_driver_sql("UPDATE ratings SET rating=7 WHERE user_id=1 AND entertainment_id=1")
                elif mutation == "catalog":
                    writer.exec_driver_sql("UPDATE entertainment SET title='Changed' WHERE id=3")
                    writer.exec_driver_sql("INSERT INTO entertainment(id,title,media_type) VALUES (9,'New','MOVIE')")
                else:
                    writer.exec_driver_sql("""INSERT INTO entertainment_logs
                        (user_id, entertainment_id, action, logged_at, created_at, updated_at)
                        VALUES(1,3,'WATCHED',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
                if backend == "sqlite":
                    if mutation != "catalog":
                        writer.execute(sa.update(Account).where(Account.user_id == 1)
                                       .values(preference_generation=2))
                    names = {"rating": ["ratings"], "catalog": ["catalog", "content"], "log": []}
                    writer.execute(sa.update(Counter).where(Counter.name.in_(names[mutation]))
                                   .values(generation=2))
            if mutation != "log":
                assert manager.build("content" if mutation == "catalog" else "collaborative")
        finally:
            resume.wait()
        original, info = future.result(timeout=5)
    assert original == expected and info.outcome == "miss"
    assert cache.writes == cache.reads and len(cache.writes) == 1
    new, info = serve(engine, who, manager.capture(), cache)
    assert info.outcome == "miss" and cache.writes[0] != cache.writes[1]
    if mutation == "log":
        assert all(row["media"]["id"] != 3 for row in new)
    if mutation == "catalog":
        assert any(row["media"]["id"] == 9 for row in new)
    with engine.connect() as conn:
        conn.exec_driver_sql("UPDATE entertainment SET poster_url='rollback' WHERE id=3")
        conn.rollback()
    assert serve(engine, who, manager.capture(), cache)[1].outcome == "hit"
    assert engine.pool.checkedout() == 0


def test_timeout_retry_settings(monkeypatch):
    from app.core import redis as connection

    monkeypatch.setattr(connection, "cache_url",
                        "redis://localhost:6379/0?socket_timeout=60&socket_connect_timeout=60")
    with connection.new_client() as client:
        options = client.connection_pool.connection_kwargs
        assert options["socket_connect_timeout"] == options["socket_timeout"] == .2
        assert client.get_retry().get_retries() == 0


def test_disposable_redis(database, manager, monkeypatch):
    """Use only a newly created private Unix socket. No application URL or TCP listener."""
    from pathlib import Path
    import shutil
    import socket
    import subprocess
    from tempfile import TemporaryDirectory
    import time

    from app.core import redis as connection
    from postgres_storage import socket_directory

    server = shutil.which("valkey-server") or shutil.which("redis-server")
    if not server:
        pytest.skip("No private Redis or Valkey executable")
    with TemporaryDirectory() as root, socket_directory(root) as host:
        path = Path(host) / "test.sock"
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(path))
            except PermissionError:
                pytest.skip("Unix socket binding unavailable")
        path.unlink()
        monkeypatch.setattr(connection, "cache_url", "unix://" + str(path))
        proc = subprocess.Popen([server, "--port", "0", "--unixsocket", str(path), "--unixsocketperm",
                                 "700", "--dir", root, "--save", "", "--appendonly", "no"],
                                cwd=root, stdout=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 5
            with connection.new_client() as client:
                while True:
                    try:
                        if client.ping():
                            break
                    except redis.ConnectionError:
                        assert proc.poll() is None and time.monotonic() < deadline
                        time.sleep(.02)
                who, state = principal(database), manager.capture()
                with Session(database) as db:
                    key = policy(*request_snapshot(db, 1), state).identity.key()
                assert serve(database, who, state, client)[1].outcome == "miss"
                assert 0 < client.ttl(key) <= settings.RECOMMENDATION_CACHE_TTL
                assert serve(database, who, state, client)[1].outcome == "hit"
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def test_read_only_probe_uses_real_v2_payload(database, manager, monkeypatch):
    from contextlib import nullcontext
    from app.benchmarks.metrics import Config
    from app.benchmarks.network import cache_report
    from app.core import redis as connection

    cache = FakeRedis()
    state = manager.capture()
    serve(database, principal(database), state, cache)
    original = dict(cache.data)
    probe = SimpleNamespace(get=cache.data.get)
    monkeypatch.setattr(connection, "new_client", lambda: nullcontext(probe))
    config = Config(cache=True, iterations=2, warmups=0)
    assert cache_report(config, 1, database, state)["status"] == "measured"
    assert cache.data == original
    advance(database, "catalog")
    assert cache_report(config, 1, database, state)["metrics_ms"]["hit"]["count"] == 0
    assert cache.data == original


def test_postgresql_request_is_read_only_and_validates_account(postgres_service):
    engine = postgres_service.sessions.kw["bind"]
    manager = setup_models(engine)
    old = principal(engine, 5)

    class Probe(FakeRedis):
        def get(self, key):
            assert db.scalar(sa.text("SHOW transaction_isolation")) == "repeatable read"
            assert db.scalar(sa.text("SHOW transaction_read_only")) == "on"
            return super().get(key)

    cache = Probe()
    with Session(engine) as db:
        assert recommendations(db, old, manager.capture(), cache)[1].outcome == "miss"
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM users WHERE id=5")
        conn.exec_driver_sql("INSERT INTO users VALUES(5,'other','other@example.org','x')")
    with pytest.raises(HTTPException):
        serve(engine, old, manager.capture(), cache)
    new = principal(engine, 5)
    assert new.account_revision != old.account_revision
    with Session(engine) as db:
        assert recommendations(db, new, manager.capture(), cache)[1].outcome == "miss"
    assert len(set(cache.writes)) == 2
