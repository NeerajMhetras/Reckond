"""Process-local model ownership. Builds are synchronous and explicitly requested."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
import logging
import time
from threading import Lock
from typing import Literal
from uuid import UUID

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.recommendation import collaborative_engine as cf, content_engine as content
from app.recommendation.content_metadata import load_media_for_features
from app.recommendation.generations import GlobalSnapshot, global_snapshot
from app.recommendation.operations import Metrics

Kind = Literal["content", "collaborative"]
KINDS = ("content", "collaborative")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Version:
    epoch: UUID
    generation: int

    @classmethod
    def from_snapshot(cls, snapshot: GlobalSnapshot, kind: Kind):
        if kind not in KINDS:
            raise ValueError(kind)
        return cls(snapshot.epoch, snapshot.content_generation if kind == "content"
                   else snapshot.ratings_generation)


@dataclass(frozen=True)
class Candidate:
    kind: Kind
    version: Version
    model: content.ContentModel | cf.CollaborativeModel | None

    def __post_init__(self):
        expected = {"content": content.ContentModel, "collaborative": cf.CollaborativeModel}
        if self.kind not in expected or (self.model is not None and not isinstance(self.model, expected[self.kind])):
            raise TypeError("Model does not match source")


@dataclass(frozen=True)
class Published:
    content: Candidate | None = None
    collaborative: Candidate | None = None

    @property
    def epoch(self) -> UUID | None:
        present = self.content or self.collaborative
        return present.version.epoch if present else None

    def freshness(self, kind: Kind, snapshot: GlobalSnapshot) -> str:
        target = Version.from_snapshot(snapshot, kind)
        candidate = getattr(self, kind)
        if candidate is None:
            return "missing"
        version = candidate.version
        if version.epoch != target.epoch:
            return "epoch_mismatch"
        if version.generation != target.generation:
            return "stale" if version.generation < target.generation else "future"
        return "current" if candidate.model is not None else "empty"


@dataclass(frozen=True)
class BuildStatus:
    running: bool = False
    error: str | None = None
    observed: Version | None = None
    outcome: str = "idle"


@contextmanager
def input_session(engine: Engine):
    with Session(engine, autoflush=False) as db, read_snapshot(db):
        yield db


@contextmanager
def read_snapshot(db: Session):
    """Start a fresh read transaction before the first data query."""
    with db.begin():
        if db.get_bind().dialect.name == "postgresql":
            db.connection().exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        elif db.get_bind().dialect.name == "sqlite":
            # sqlite3 legacy mode otherwise starts no transaction on a SELECT.
            conn = db.connection()
            if not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql("BEGIN")
        yield db


def build_candidate(engine: Engine, kind: Kind, *, _mark=None, _probe=None) -> Candidate:
    """Materialize scalar rows before ending the transaction. Fit only after checkin."""
    with input_session(engine) as db:
        with (_probe(db.connection()) if _probe else nullcontext()):
            version = Version.from_snapshot(global_snapshot(db), kind)
            # Both loaders fully materialize lists. Exhausting the iterator releases
            # the input list before TF-IDF fitting or vector centering.
            if kind == "content":
                inputs = iter(load_media_for_features(db))
            else:
                inputs = iter(cf.load_ratings(db))
    if _mark:
        _mark("metadata_load" if kind == "content" else "ratings_load")
    if kind == "content":
        try:
            model = content.build_content_model(inputs, _mark=_mark)
        except ValueError as exc:
            if "empty vocabulary" not in str(exc):
                raise
            model = None
    else:
        model = cf.build_collaborative_model(inputs)
        if not model.user_ratings:
            model = None
    return Candidate(kind, version, model)


class ModelManager:
    def __init__(self, engine: Engine):
        self.metrics = Metrics()
        self._engine = engine
        self._lock = Lock()
        self._state = Published()
        self._status = {kind: BuildStatus() for kind in KINDS}
        self._closed = False

    def capture(self) -> Published:
        with self._lock:
            return self._state

    def published_version(self, kind: Kind) -> tuple[Version | None, bool]:
        """Return only metadata so the event loop never owns a retired model."""
        with self._lock:
            candidate = getattr(self._state, kind)
            return (candidate.version, candidate.model is None) if candidate else (None, False)

    def ready_for(self, snapshot):
        with self._lock:
            return all(self._state.freshness(kind, snapshot) == "current" for kind in KINDS)

    def published_details(self, kind: Kind):
        # Only constant-time aggregate lookups. No retained model references.
        with self._lock:
            candidate = getattr(self._state, kind)
            if not candidate:
                return None, False, {}
            if candidate.model is None:
                return candidate.version, True, {}
            if kind == "content":
                return candidate.version, False, dict(titles=len(candidate.model.media_ids))
            return candidate.version, False, dict(
                users=len(candidate.model.user_ratings), items=len(candidate.model.item_vectors),
                ratings=candidate.model.rating_count)

    def read_generations(self) -> GlobalSnapshot:
        with input_session(self._engine) as db:
            return global_snapshot(db)

    def status(self, kind: Kind) -> BuildStatus:
        with self._lock:
            return self._status[kind]

    def initialize(self):
        for kind in KINDS:
            self.build(kind)

    def build(self, kind: Kind) -> bool:
        """Return False on contention, failure, rejection or shutdown. Never queue."""
        with self._lock:
            if self._closed or self._status[kind].running:
                return False
            self._status[kind] = BuildStatus(running=True, outcome="building")
        self.metrics.started(kind)
        started = time.monotonic()
        failed = False
        try:
            return self.publish(build_candidate(self._engine, kind))
        except Exception as exc:
            failed = True
            with self._lock:
                self._status[kind] = BuildStatus(running=True, error=type(exc).__name__,
                                                 outcome="closed" if self._closed else "failed")
            logger.debug("%s model build failed (%s)", kind, type(exc).__name__)
            return False
        finally:
            self.metrics.finished(kind, time.monotonic() - started, failed)
            with self._lock:
                self._status[kind] = replace(self._status[kind], running=False)

    def publish(self, candidate: Candidate) -> bool:
        accepted = self._publish(candidate)
        self.metrics.publication(candidate, accepted)
        return accepted

    def _publish(self, candidate: Candidate) -> bool:
        """Validate outside the lock. Concurrent epoch changes invalidate the check."""
        kind = candidate.kind
        with self._lock:
            if self._closed:
                return False
            before = self._state
        with input_session(self._engine) as db:
            target = Version.from_snapshot(global_snapshot(db), kind)
        with self._lock:
            state = self._state
            current = getattr(state, kind)
            same_epoch = state.epoch is None or state.epoch == target.epoch
            version = candidate.version
            if self._closed:
                return False
            if version.epoch != target.epoch or (state is not before and not same_epoch):
                outcome = "epoch_mismatch"
            elif version.generation > target.generation:
                outcome = "future"
            elif same_epoch and current and current.version.generation >= version.generation:
                outcome = "superseded"
            else:
                # Never combine models from two installations.
                self._state = replace(state if same_epoch else Published(), **{kind: candidate})
                outcome = "published"
            self._status[kind] = BuildStatus(self._status[kind].running, observed=target, outcome=outcome)
            return outcome == "published"

    def stop_publication(self):
        """Fence workers immediately, independently of potentially expensive disposal."""
        with self._lock:
            self._closed = True
            for kind, status in self._status.items():
                self._status[kind] = replace(status, outcome="closed")

    def shutdown(self):
        self.stop_publication()
        with self._lock:
            previous = self._state
            self._state = Published()
        # Potentially large object graphs are released outside the lock.
        del previous
