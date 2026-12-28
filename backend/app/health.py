"""Readiness samples dependencies without submitting duplicate stalled probes."""
import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.recommendation.generations import global_snapshot

router = APIRouter(prefix="/health")


def database_probe(engine):
    with Session(engine) as db:
        if engine.dialect.name == "postgresql":
            db.execute(text("SET LOCAL statement_timeout = 750"))
        db.execute(text("SELECT 1"))
        try:
            return global_snapshot(db)
        except Exception as exc:
            if isinstance(exc, DBAPIError) and exc.connection_invalidated:
                raise
            # A missing tracking table must not gate unrelated application traffic.
            return None


class Probes:
    def __init__(self, manager, engine, ping, timeout=1.0):
        self.manager = manager
        self.timeout = timeout
        self._checks = {"postgres": lambda: database_probe(engine), "redis": ping}
        self._running = {}

    async def check(self, name):
        task = self._running.get(name)
        if task is None or task.done():
            task = asyncio.create_task(asyncio.to_thread(self._checks[name]))
            # A slow task may finish after the caller timed out.
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self._running[name] = task
        done, _ = await asyncio.wait({task}, timeout=self.timeout)
        ok = bool(done) and task.exception() is None
        result = task.result() if ok else None
        if name == "redis":
            ok = ok and bool(result)
        self.manager.metrics.transition(name, ok)
        return ok, result

    async def report(self):
        (pg, snapshot), (cache, _) = await asyncio.gather(self.check("postgres"), self.check("redis"))
        ready = snapshot is not None and self.manager.ready_for(snapshot)
        return dict(ready=pg, postgres=pg, redis=cache, models_ready=ready,
                    recommendations="unavailable" if snapshot is None else
                    "ready" if ready else "degraded")


@router.get("/live")
async def live():
    return {"live": True}


@router.get("/ready")
async def ready(request: Request):
    report = await request.app.state.probes.report()
    return JSONResponse(report, status_code=200 if report["ready"] else 503,
                        headers={"Cache-Control": "no-store"})
