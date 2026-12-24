"""Instrument one real Uvicorn process. No diagnostic HTTP routes or production hooks."""
import asyncio
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
import sys
from threading import Lock
import time
import weakref

from sqlalchemy import event
import uvicorn

from app.core import security
from app.database.database import engine
from app.main import app
from app.recommendation import lifecycle as life, refresh, request
from .metrics import stats


def memory():
    try:
        lines = Path("/proc/self/smaps_rollup").read_text().splitlines()
        return {line.split(":")[0].lower(): int(line.split()[1]) / 1024
                for line in lines if line.startswith(("Rss:", "Pss:"))}
    except OSError:
        return {}


def serve(root):
    active, peaks = Counter(), Counter()
    samples = defaultdict(list)
    events, retired = [], []
    lock = Lock()

    def change(name, n):
        with lock:
            active[name] += n
            peaks[name] = max(peaks[name], active[name])

    event.listen(engine, "checkout", lambda *_: change("connections", 1))
    event.listen(engine, "checkin", lambda *_: change("connections", -1))

    def instrument(module, attr, name):
        original = getattr(module, attr)

        def measured(*args, **kwargs):
            start = time.monotonic()
            change(name, 1)
            try:
                gate = root / ("hold-" + name)
                if gate.exists() and not (root / ("entered-" + name)).exists():
                    (root / ("entered-" + name)).touch()
                    while gate.exists():
                        if time.monotonic() - start > 60:
                            raise TimeoutError(name)
                        time.sleep(.01)
                return original(*args, **kwargs)
            finally:
                samples[name].append((time.monotonic() - start) * 1000)
                change(name, -1)
        setattr(module, attr, measured)

    instrument(security, "_principal", "jwt")
    instrument(request, "request_snapshot", "generation_query")
    instrument(request, "recommend_for_user", "score")
    # Include queued submissions, even if the manager would reject a duplicate.
    start_refresh = refresh.RefreshCoordinator.start

    def start(coordinator):
        submit = coordinator._build_pool.submit

        def tracked(function, kind):
            name = "outstanding_" + kind
            change(name, 1)
            try:
                future = submit(function, kind)
            except Exception:
                change(name, -1)
                raise
            future.add_done_callback(lambda _: change(name, -1))
            return future

        coordinator._build_pool.submit = tracked
        start_refresh(coordinator)

    refresh.RefreshCoordinator.start = start
    build = life.build_candidate

    def candidate(engine, kind, **kwargs):
        change("build_" + kind, 1)
        try:
            return build(engine, kind, **kwargs)
        finally:
            change("build_" + kind, -1)

    life.build_candidate = candidate
    instrument(life.content, "build_content_model", "content")
    instrument(life.cf, "build_collaborative_model", "collaborative")
    instrument(engine.pool, "connect", "pool_acquire")

    class Observer(logging.Handler):
        def emit(self, record):
            if record.msg in ("model_target_observed", "model_build_started", "model_build_finished"):
                events.append(dict(at=time.monotonic(), event=record.msg, kind=record.kind,
                                   desired=record.desired, published=record.published,
                                   duration=record.duration))

    refresh.logger.setLevel(logging.INFO)
    refresh.logger.addHandler(Observer())
    publish = life.ModelManager.publish

    def observed(manager, candidate):
        previous = getattr(manager.capture(), candidate.kind)
        if previous and previous.model is not None:
            retired.append(weakref.ref(previous.model))
            for key, value in memory().items():
                with lock:
                    peaks["overlap_" + key] = max(peaks["overlap_" + key], value)
                    peaks[key] = max(peaks[key], value)
        return publish(manager, candidate)

    life.ModelManager.publish = observed
    fence = life.ModelManager.stop_publication

    def stop(manager):
        fence(manager)
        (root / "fenced").touch()

    life.ModelManager.stop_publication = stop
    original = app.router.lifespan_context

    async def monitor(coordinator):
        while True:
            mem = memory()
            with lock:
                for key, value in mem.items():
                    peaks[key] = max(peaks[key], value)
            state = {k: coordinator.status(k) for k in life.KINDS}
            state.update(memory=mem, peaks=dict(peaks), active=dict(active), events=events,
                         retired_alive=sum(ref() is not None for ref in retired))
            (root / "new").write_text(json.dumps(state))
            (root / "new").replace(root / "status")
            if (root / "stop").exists():
                server.should_exit = True
            await asyncio.sleep(.05)

    @asynccontextmanager
    async def lifespan(application):
        async with original(application):
            task = asyncio.create_task(monitor(application.state.recommendation_refresh))
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        manager = application.state.recommendation_models
        if manager.capture() != life.Published() or engine.pool.checkedout() or any(active.values()):
            raise RuntimeError("Resources still active")
        (root / "timings").write_text(json.dumps({k: stats(v) for k, v in samples.items()}))
        (root / "clean").touch()

    app.router.lifespan_context = lifespan

    async def counted(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        if scope["path"] == "/":
            # Label only the benchmark transport. Preserve the real endpoint body.
            overlap = b"overlap" if active["http"] and active["content"] else b"other"
            original_send = send

            async def labelled(message):
                if message["type"] == "http.response.start":
                    message["headers"].append((b"x-lab-work", overlap))
                await original_send(message)

            send = labelled
        change("http", 1)
        try:
            await app(scope, receive, send)
        finally:
            change("http", -1)

    server = uvicorn.Server(uvicorn.Config(counted, uds=str(root / "http"), interface="asgi3",
                                          access_log=False, log_level="warning", loop="asyncio"))
    server.run()


if __name__ == "__main__":
    from app.core.config import settings
    root = Path(sys.argv[1]).resolve()
    expected = f"postgresql+psycopg2://tester@/postgres?host={root.parent}&port=5432"
    if settings.DATABASE_URL != expected or settings.REDIS_URL != f"unix://{root.parent}/redis.sock":
        raise RuntimeError("Expected isolated services")
    serve(root)
