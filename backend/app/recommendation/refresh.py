"""Event-loop-owned refresh scheduling. Only ModelManager owns model objects."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
import random
import time

from app.core.config import RefreshSettings
from app.recommendation.lifecycle import KINDS, Kind, ModelManager, Version
from app.recommendation.operations import utc

logger = logging.getLogger(__name__)


@dataclass
class Retry:
    failures: int = 0
    retry_at: float | None = None
    error: str | None = None

    def fail(self, now, error, settings, jitter):
        self.failures += 1
        self.error = error
        ceiling = min(settings.retry_max, settings.retry_initial * 2 ** min(60, self.failures - 1))
        self.retry_at = now + ceiling * jitter(.8, 1.)

    def reset(self):
        self.failures = 0
        self.retry_at = self.error = None


@dataclass
class Batch:
    debounce: float
    max_delay: float
    desired: Version | None = None
    first_at: float | None = None
    due_at: float | None = None
    started: float | None = None
    duration: float | None = None
    last_publication: float | None = None
    retry: Retry = field(default_factory=Retry)
    wake: asyncio.Event = field(default_factory=asyncio.Event)

    def observe(self, version: Version, published: Version | None, now: float):
        previous = self.desired
        rotated = previous is None or previous.epoch != version.epoch
        if rotated:
            self.clear()
        elif version.generation < previous.generation:
            # A poll opened before a build's newer validation snapshot.
            return
        self.desired = version
        if published and published.epoch == version.epoch and published.generation >= version.generation:
            # An in-flight poll can trail publication. Never rebuild downwards.
            self.clear()
        elif rotated or (previous == version and self.started is None and self.due_at is None):
            self.due_at = now
        elif previous != version:
            if self.first_at is None:
                self.first_at = now
            self.due_at = min(now + self.debounce, self.first_at + self.max_delay)
        self.wake.set()

    def clear(self):
        self.first_at = self.due_at = None
        self.retry.reset()

    @property
    def deadline(self):
        if self.due_at is None:
            return None
        return max(self.due_at, self.retry.retry_at or self.due_at)


class RefreshCoordinator:
    """One polling coroutine and one serial consumer per slot, all on the app loop."""

    def __init__(self, manager: ModelManager, settings: RefreshSettings, *,
                 clock=time.monotonic, jitter=random.uniform):
        self.manager = manager
        self.settings = settings
        self.clock = clock
        self.jitter = jitter
        self._batches = {
            "content": Batch(settings.content_debounce, settings.content_max_delay),
            "collaborative": Batch(settings.collaborative_debounce, settings.collaborative_max_delay),
        }
        self._poll_retry = Retry()
        self._next_poll = None
        self._last_poll = None
        self._last_poll_failure = None
        self._poll_pool = ThreadPoolExecutor(1, thread_name_prefix="model-poll")
        self._build_pool = ThreadPoolExecutor(2, thread_name_prefix="model-build")
        self._tasks = []
        self._closing = None

    def start(self):
        if self._tasks or self._closing:
            raise RuntimeError("Refresh coordinator cannot be restarted")
        self._tasks = [asyncio.create_task(self._poll_loop(), name="model-poll")]
        self._tasks.extend(asyncio.create_task(self._worker(k), name=f"refresh-{k}") for k in KINDS)

    def status(self, kind: Kind) -> dict:
        """Point-in-time metadata for callers on the application loop."""
        batch = self._batches[kind]
        desired = batch.desired
        published, empty, dimensions = self.manager.published_details(kind)
        lag = None
        if not desired:
            freshness = "unknown"
        elif not published:
            freshness = "missing"
        elif desired.epoch != published.epoch:
            freshness = "epoch_mismatch"
        else:
            lag = desired.generation - published.generation
            freshness = "stale" if lag > 0 else "future" if lag < 0 else "empty" if empty else "current"
        return dict(kind=kind, epoch=str(desired.epoch) if desired else None,
                    desired=desired.generation if desired else None,
                    published_epoch=str(published.epoch) if published else None,
                    published=published.generation if published else None,
                    dimensions=dimensions, freshness=freshness, lag=lag, active=batch.started is not None,
                    pending=batch.due_at is not None, deadline=batch.deadline,
                    started=batch.started, duration=batch.duration,
                    last_publication=batch.last_publication, **vars(batch.retry))

    def poll_status(self):
        return dict(next_poll=self._next_poll, last_success=self._last_poll,
                    last_failure=self._last_poll_failure, **vars(self._poll_retry))

    async def _poll(self):
        try:
            snapshot = await asyncio.get_running_loop().run_in_executor(
                self._poll_pool, self.manager.read_generations)
        except Exception as exc:
            self._last_poll_failure = utc()
            now = self.clock()
            self._poll_retry.fail(now, type(exc).__name__, self.settings, self.jitter)
            self._next_poll = self._poll_retry.retry_at
            if self._poll_retry.failures == 1:
                logger.warning("model_poll_failed", extra=dict(self.poll_status(), dependency="postgres",
                                                               retry_seconds=self._next_poll - now))
            return
        if self._poll_retry.failures:
            logger.info("model_poll_recovered")
        self._poll_retry.reset()
        now = self.clock()
        self._last_poll = now
        self._next_poll = now + self.settings.poll_seconds
        for kind, batch in self._batches.items():
            version = Version.from_snapshot(snapshot, kind)
            changed = batch.desired != version
            initial = batch.desired is None
            coalesced = batch.due_at is not None
            batch.observe(version, self.manager.published_version(kind)[0], now)
            if changed:
                logger.info("model_target_observed", extra=dict(
                    self.status(kind), initial=initial, coalesced=coalesced))

    async def _poll_loop(self):
        while self._closing is None:
            await self._poll()
            await asyncio.sleep(max(0, self._next_poll - self.clock()))

    async def _worker(self, kind):
        batch = self._batches[kind]
        while self._closing is None:
            batch.wake.clear()
            due = batch.deadline
            if due is None:
                await batch.wake.wait()
            elif due > self.clock():
                try:
                    await asyncio.wait_for(batch.wake.wait(), max(0, due - self.clock()))
                except TimeoutError:
                    pass
            else:
                await self._build(kind)

    async def _build(self, kind):
        batch = self._batches[kind]
        target = batch.desired
        current, _ = self.manager.published_version(kind)
        if current and current.epoch == target.epoch and current.generation >= target.generation:
            batch.clear()
            return
        # Observations during construction start a separate, bounded batch.
        batch.first_at = batch.due_at = batch.retry.retry_at = None
        batch.started = self.clock()
        if not batch.retry.failures:
            logger.info("model_build_started", extra=dict(self.status(kind), initial=current is None))
        else:
            logger.debug("model_build_retry_started", extra=self.status(kind))
        try:
            accepted = await asyncio.get_running_loop().run_in_executor(
                self._build_pool, self.manager.build, kind)
            result = self.manager.status(kind)
            error = result.error or result.outcome
            observed = result.observed
        except Exception as exc:
            accepted, observed, error = False, None, type(exc).__name__

        now = self.clock()
        batch.duration = now - batch.started
        batch.started = None
        published = self.manager.published_version(kind)[0]
        if accepted:
            batch.last_publication = now
            batch.retry.reset()
        # Validation can see changes before the next poll. Only a poll switches
        # the coordinator's epoch, so an old completion cannot undo a rotation.
        if observed and observed.epoch == batch.desired.epoch:
            batch.observe(observed, published, now)
        if published == batch.desired:
            batch.clear()
        elif target.epoch != batch.desired.epoch:
            batch.due_at = now
        elif observed and observed.epoch != batch.desired.epoch:
            # Wait for a full snapshot of both targets before scheduling in a new epoch.
            batch.clear()
        elif not accepted:
            batch.retry.fail(now, error, self.settings, self.jitter)
            batch.due_at = now
        elif batch.due_at is None:
            batch.observe(batch.desired, published, now)
        if batch.retry.failures == 1:
            logger.warning("model_build_failed", extra=dict(self.status(kind),
                                                           retry_seconds=batch.retry.retry_at - now))
        elif not batch.retry.failures:
            logger.info("model_build_finished", extra=self.status(kind))
        else:
            logger.debug("model_build_retry", extra=dict(self.status(kind), retry_seconds=batch.retry.retry_at - now))

    def _join(self):
        self._poll_pool.shutdown(wait=True, cancel_futures=True)
        self._build_pool.shutdown(wait=True, cancel_futures=True)
        self.manager.shutdown()

    async def _drain(self):
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await asyncio.to_thread(self._join)
        for batch in self._batches.values():
            batch.started = None

    async def shutdown(self):
        if self._closing is None:
            self.manager.stop_publication()
            for task in self._tasks:
                task.cancel()
            for batch in self._batches.values():
                batch.clear()
            self._next_poll = None
            self._poll_retry.retry_at = None
            self._closing = asyncio.create_task(self._drain())
        await asyncio.shield(self._closing)
