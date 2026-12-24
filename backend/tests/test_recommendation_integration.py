"""Full lifespan, private PostgreSQL, Redis and independent Uvicorn interpreters."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.benchmarks.isolated import Lab, PATH, ingest, until
from app.models import User
from app.recommendation.cache import CACHE_HEADER
from model_fixtures import database, populate


@pytest.fixture
def lab():
    if (os.geteuid() == 0 or not all(map(shutil.which, ("initdb", "pg_ctl")))
            or not (shutil.which("redis-server") or shutil.which("valkey-server"))):
        pytest.skip("Private PostgreSQL and Redis or Valkey required")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, socket.socket(socket.AF_UNIX) as probe:
        try:
            probe.bind(str(Path(tmp) / "probe"))
        except PermissionError:
            pytest.skip("Sandbox denies Unix sockets")
    with ExitStack() as stack:
        instance = Lab(stack, fast=True)
        with Session(instance.engine) as db, db.begin():
            populate(db)
            db.execute(sa.text("SELECT setval(pg_get_serial_sequence('entertainment','id'),5)"))
        yield instance


def fetch(worker, headers, outcome):
    response = worker.client.get(PATH, headers=headers)
    assert response.status_code == 200
    assert response.headers[CACHE_HEADER] == outcome
    return response.json()


def test_application_mutations_and_shutdown(lab):
    auth = lab.auth(1)
    worker = lab.worker("content")
    worker.entered("content")
    fetch(worker, auth, "bypass")
    worker.release("content")

    def refreshed():
        state = worker.current()
        rows = fetch(worker, auth, "miss")
        assert rows and rows == fetch(worker, auth, "hit")
        return state

    refreshed()
    for score in (7, 9, None):
        before = lab.snapshot()
        if score:
            worker.client.post("/ratings/", json=dict(entertainment_id=3, rating=score),
                               headers=auth).raise_for_status()
        else:
            worker.client.delete("/ratings/3", headers=auth).raise_for_status()
        assert lab.snapshot().ratings_generation == before.ratings_generation + 1
        refreshed()

    before = lab.snapshot()
    log = worker.client.post("/logs/", headers=auth, json=dict(
        entertainment_id=3, action="watched", logged_at="2026-01-01T00:00:00")).raise_for_status()
    refreshed()
    worker.client.delete(f"/logs/{log.json()['id']}", headers=auth).raise_for_status()
    refreshed()
    assert before == lab.snapshot()

    worker.hold("content")
    ingest(lab.engine, 100)
    worker.entered("content")
    assert lab.snapshot().content_generation == before.content_generation + 1
    with lab.engine.begin() as db:
        db.exec_driver_sql("UPDATE entertainment SET description='New stars' WHERE id=3")
    fetch(worker, auth, "bypass")
    worker.release("content")
    state = refreshed()
    assert state["content"]["published"] == before.content_generation + 2
    assert [e["published"] for e in state["events"] if e["kind"] == "content"
            and e["event"] == "model_build_finished"][-2:] == [
                before.content_generation + 1, before.content_generation + 2]
    lab.offline()
    fetch(worker, auth, "read_failure")
    lab.online()
    refreshed()
    with lab.engine.begin() as db:
        db.exec_driver_sql("UPDATE recommendation_tracking_epoch SET epoch=gen_random_uuid()")
    refreshed()
    cold = lab.auth(5)
    fetch(worker, cold, "miss")
    with Session(lab.engine) as db, db.begin():
        db.execute(sa.delete(User).where(User.id == 5))
        db.add(User(id=5, username="new", email="new@example.invalid", password_hash="!"))
    assert worker.client.get(PATH, headers=cold).status_code == 401
    fetch(worker, lab.auth(5), "miss")

    worker.hold("content")
    ingest(lab.engine, 101)
    worker.entered("content")
    (worker.path / "stop").touch()
    until((worker.path / "fenced").exists)
    worker.release("content")
    worker.close()


def test_shared_cache_across_publication_and_restart(lab):
    auth = lab.auth(1)
    a, b = lab.worker(), lab.worker()
    a.current()
    b.current()
    rows = fetch(a, auth, "miss")
    assert rows == fetch(b, auth, "hit")
    with lab.engine.begin() as db:
        db.exec_driver_sql("UPDATE entertainment SET language='en' WHERE id=3")
    b.hold("score")
    b.hold("collaborative")
    with ThreadPoolExecutor(2) as pool:
        old = pool.submit(fetch, b, auth, "miss")
        try:
            b.entered("score")
            a.client.post("/ratings/", headers=auth, json=dict(
                entertainment_id=3, rating=8)).raise_for_status()
            b.entered("collaborative")
            a.current()
            current = fetch(a, auth, "miss")
            fetch(b, auth, "bypass")
            b.release("collaborative")
            assert b.current()["retired_alive"] >= 1
            assert fetch(b, auth, "hit") == current
        finally:
            b.release("score")
            b.release("collaborative")
        assert 3 in {row["media"]["id"] for row in old.result()}
    assert 3 not in {row["media"]["id"] for row in current}
    for worker in (a, b):
        state = worker.current()
        for kind in ("content", "collaborative"):
            assert state["peaks"]["outstanding_" + kind] == state["peaks"]["build_" + kind] == 1
        assert fetch(worker, auth, "hit") == current
        until(lambda: not worker.status()["retired_alive"] and not worker.status()["active"]["connections"])
    b.close()
    replacement = lab.worker()
    replacement.current()
    for worker in (a, replacement):
        assert fetch(worker, auth, "hit") == current


def test_authenticated_lifespan_without_sockets(database, monkeypatch):
    """Same route, background tasks and JWT verification with isolated local substitutes."""
    from threading import Event

    from fastapi.testclient import TestClient
    from app import main
    from app.api.routers import recommendation
    from app.core.config import RefreshSettings
    from app.core.security import Principal, create_access_token
    from app.database import dependencies
    from app.recommendation import lifecycle
    from app.recommendation.generations import user_snapshot
    from model_fixtures import advance

    with Session(database) as db, db.begin():
        populate(db)
    with Session(database) as db:
        account = Principal(1, user_snapshot(db, 1).account_revision)
    auth = {"Authorization": "Bearer " + create_access_token(account.claims())}

    class Cache(dict):
        def setex(self, key, ttl, value):
            self[key] = value
            return True

    entered, release = Event(), Event()
    original = lifecycle.content.build_content_model

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(main, "engine", database)
    monkeypatch.setattr(main, "check_redis", lambda: True)
    monkeypatch.setattr(main, "close_redis", lambda: None)
    monkeypatch.setattr(main.settings, "RECOMMENDATION_REFRESH",
                        RefreshSettings(poll_seconds=.03, content_debounce=.03))
    monkeypatch.setattr(recommendation, "redis_client", Cache())
    monkeypatch.setattr(dependencies, "SessionLocal", sa.orm.sessionmaker(database))
    monkeypatch.setattr(lifecycle.content, "build_content_model", paused)
    with TestClient(main.app) as client:
        manager = main.app.state.recommendation_models
        try:
            assert entered.wait(5)
            assert client.get(PATH, headers=auth).headers[CACHE_HEADER] == "bypass"
        finally:
            release.set()
        until(lambda: manager.capture().content and manager.capture().collaborative, 5)
        response = client.get(PATH, headers=auth)
        assert response.headers[CACHE_HEADER] == "miss"
        assert 3 in {row["media"]["id"] for row in response.json()}
        assert client.get(PATH, headers=auth).headers[CACHE_HEADER] == "hit"
        previous = manager.capture().content
        advance(database, "content")
        until(lambda: manager.capture().content is not previous, 5)
        assert client.get(PATH, headers=auth).headers[CACHE_HEADER] == "miss"
    assert manager.capture() == lifecycle.Published()
    assert database.pool.checkedout() == 0
