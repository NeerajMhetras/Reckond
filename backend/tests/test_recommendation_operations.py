import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import sys
from threading import Event

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy.orm import Session

from app import health, main
from app.core.config import RefreshSettings, Settings
from app.recommendation import diagnostics
from app.recommendation.lifecycle import ModelManager
from app.recommendation.operations import Metrics
from app.recommendation.refresh import RefreshCoordinator
from app.recommendation.request import CacheInfo
from app.scripts import recommendation_status
from model_fixtures import advance, database, populate


@pytest.fixture
def manager(database):
    with Session(database) as db, db.begin():
        populate(db)
    models = ModelManager(database)
    yield models
    models.shutdown()
    assert database.pool.checkedout() == 0


@pytest.mark.asyncio
async def test_health_is_separate_from_model_and_cache_availability(database, manager, monkeypatch, caplog):
    app = FastAPI()
    app.include_router(health.router)
    online = True
    probes = app.state.probes = health.Probes(manager, database, lambda: online)
    caplog.set_level(logging.INFO)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/health/live")).json() == {"live": True}
        assert not probes._running
        response = await client.get("/health/ready")
        assert response.status_code == 200 and response.json()["recommendations"] == "degraded"
        assert not manager.capture().content
        await asyncio.to_thread(manager.initialize)
        assert (await client.get("/health/ready")).json()["models_ready"]
        online = False
        response = await client.get("/health/ready")
        assert response.status_code == 200 and response.json() == dict(
            ready=True, postgres=True, redis=False, models_ready=True, recommendations="ready")
        advance(database, "ratings")
        assert (await client.get("/health/ready")).json()["recommendations"] == "degraded"
        online = True

        def fail(_):
            raise RuntimeError("postgresql://private:password@host/token")

        monkeypatch.setattr(health, "database_probe", fail)
        for _ in range(3):
            response = await client.get("/health/ready")
            assert response.status_code == 503
            assert "password" not in response.text and "RuntimeError" not in response.text
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/diagnostics")).status_code == 404
    assert "password" not in caplog.text and caplog.messages.count("postgres_degraded") == 1
    assert caplog.messages.count("redis_degraded") == caplog.messages.count("redis_recovered") == 1


@pytest.mark.asyncio
async def test_stalled_checks_share_work_and_time_out(manager, database, monkeypatch):
    gate = Event()
    entered = Event()
    calls = []

    def blocked(_):
        calls.append(1)
        entered.set()
        gate.wait(5)

    monkeypatch.setattr(health, "database_probe", blocked)
    probes = health.Probes(manager, database, lambda: True, timeout=.05)
    try:
        async with asyncio.timeout(2):
            results = await asyncio.gather(*(probes.report() for _ in range(12)))
            assert all(not r["ready"] for r in results)
            assert not (await probes.report())["ready"]
            assert entered.is_set() and len(calls) == 1
    finally:
        gate.set()
        await asyncio.gather(*probes._running.values())


@pytest.mark.parametrize("bad", [
    dict(RECOMMENDATION_CACHE_TTL=0), dict(REDIS_CONNECT_TIMEOUT=float("nan")),
    dict(REDIS_SOCKET_TIMEOUT=0), dict(DB_POOL_SIZE=0), dict(DB_MAX_OVERFLOW=-1),
    dict(DB_POOL_TIMEOUT=float("inf")), dict(RECOMMENDATION_REFRESH={"content_debounce": 61}),
    dict(RECOMMENDATION_REFRESH={"collaborative_max_delay": 1}),
])
def test_unsafe_settings(bad):
    with pytest.raises(ValueError):
        Settings(**bad)


def test_metrics_are_bounded_and_thread_safe(caplog):
    metrics = Metrics()
    caplog.set_level(logging.INFO)
    def record(_):
        for outcome, lookup, mode in [
                ("write_failure", "miss", "hybrid"), ("invalid", "invalid", "hybrid"),
                ("hit", "hit", "hybrid")]:
            metrics.request()
            metrics.response(CacheInfo(outcome, mode, "current", "current", None, lookup))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(record, range(100)))
    for _ in range(100):
        metrics.request()
        metrics.response(CacheInfo("bypass", "degraded", "missing", "stale", "degraded", "bypass"))
    assert metrics.snapshot()["counts"] == dict(requests=400, responses=400, cache_hit=100,
        cache_miss=100, cache_write_failure=100, cache_invalid=100, degraded=100, cache_bypass=100)
    assert caplog.messages.count("recommendations_degraded") == 1
    assert caplog.messages.count("redis_degraded") == 1
    for _ in range(10):
        metrics.request()
        metrics.response(CacheInfo("read_failure", "hybrid", "current", "current", None, "read_failure"))
    assert metrics.snapshot()["counts"]["cache_read_failure"] == 10
    assert caplog.messages.count("recommendations_recovered") == 1
    assert caplog.messages.count("redis_degraded") == 1


@pytest.mark.asyncio
async def test_private_sample_and_cleanup(tmp_path, database, monkeypatch, capsys):
    with Session(database) as db, db.begin():
        populate(db)
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        diagnostics.private_path(tmp_path, os.getpid())
    tmp_path.chmod(0o700)
    path = diagnostics.private_path(tmp_path, os.getpid())
    monkeypatch.setattr(main, "engine", database)
    monkeypatch.setattr(main, "check_redis", lambda: True)
    monkeypatch.setattr(main, "close_redis", lambda: None)
    monkeypatch.setattr(main.settings, "RECOMMENDATION_STATUS_DIR", tmp_path)
    app = FastAPI()
    async with main.lifespan(app):
        async with asyncio.timeout(5):
            while not path.exists():
                await asyncio.sleep(.01)
        assert path.stat().st_mode & 0o777 == 0o600
        monkeypatch.setattr(sys, "argv", ["status", str(os.getpid())])
        recommendation_status.main()
        data = json.loads(capsys.readouterr().out)
        assert data["pid"] == os.getpid() and "metrics" in data
        assert "account_revision" not in str(data)
    assert not path.exists() and not database.pool.checkedout()
    with pytest.raises(SystemExit):
        recommendation_status.main()


@pytest.mark.asyncio
async def test_failure_recovery_publication_and_private_counts(manager, monkeypatch, caplog):
    refresh = RefreshCoordinator(manager, RefreshSettings())
    caplog.set_level(logging.INFO)
    try:
        await refresh._poll()
        with monkeypatch.context() as patch:
            def broken(*args, **kwargs):
                raise ValueError("private-token")
            patch.setattr("app.recommendation.lifecycle.build_candidate", broken)
            await refresh._build("content")
        assert refresh.status("content")["retry_at"] is not None
        await refresh._build("content")
        await refresh._build("collaborative")
        assert not await asyncio.to_thread(manager.publish, manager.capture().content)
        data = diagnostics.snapshot(refresh)
        assert data["models"]["content"]["dimensions"] == {"titles": 5}
        assert data["models"]["collaborative"]["dimensions"] == dict(users=4, items=3, ratings=11)
        assert data["metrics"]["counts"]["content_rejected"] == 1
        assert data["metrics"]["counts"]["content_build_failed"] == 1
        row = data["metrics"]["builds"]["content"]
        assert row["last_failed"] <= row["last_published"] and row["last_seconds"] >= 0
        assert "private-token" not in caplog.text + json.dumps(data)
        assert "model_publication_rejected" in caplog.messages
        assert all(r.process == os.getpid() for r in caplog.records)
    finally:
        await refresh.shutdown()


def test_account_maintenance_output_is_aggregate_only(database, manager, monkeypatch, capsys):
    from sqlalchemy import text
    from app.scripts import recommendation_generations as cli

    class LocalSession(Session):
        def execute(self, statement, *args, **kwargs):
            if str(statement).startswith("SET TRANSACTION"):
                assert "READ ONLY" in str(statement)
                return
            return super().execute(statement, *args, **kwargs)

    monkeypatch.setattr(cli, "SessionLocal", lambda: LocalSession(database))
    monkeypatch.setattr(sys, "argv", ["generations", "--verify-accounts"])
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {"epoch", "catalog_generation", "content_generation",
                           "ratings_generation", "account_errors"}
    assert report["account_errors"] == 0
    with database.begin() as db:
        db.execute(text("DELETE FROM recommendation_user_generations WHERE user_id = 1"))
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["account_errors"] == 1
