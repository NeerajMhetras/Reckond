"""Bounded per-worker measurements. Only fixed dimensions enter counters and logs."""
from collections import Counter
from datetime import datetime, timezone
import logging
from threading import Lock
from time import monotonic

logger = logging.getLogger(__name__)


def utc():
    return datetime.now(timezone.utc).isoformat()


class Metrics:
    def __init__(self):
        self._lock = Lock()
        self._counts = Counter()
        self._healthy = {}
        self._last_log = {}
        self._builds = {}

    def transition(self, component, healthy):
        with self._lock:
            previous = self._healthy.get(component)
            self._healthy[component] = healthy
            if previous == healthy or (previous is None and healthy):
                return
            now = monotonic()
            key = (component, healthy)
            if key in self._last_log and now - self._last_log[key] < 60:
                return
            self._last_log[key] = now
        event = component + ("_recovered" if healthy else "_degraded")
        logger.log(logging.INFO if healthy else logging.WARNING, event, extra={"component": component})

    def request(self):
        with self._lock:
            self._counts["requests"] += 1

    def response(self, info):
        with self._lock:
            self._counts["responses"] += 1
            if info.lookup in ("hit", "miss", "read_failure", "invalid"):
                self._counts["cache_" + info.lookup] += 1
            if info.outcome in ("bypass", "write_failure"):
                self._counts["cache_" + info.outcome] += 1
            if info.mode == "degraded":
                self._counts["degraded"] += 1
        if info.lookup != "bypass":
            self.transition("redis", info.lookup != "read_failure" and info.outcome != "write_failure")
        if info.mode in ("degraded", "hybrid"):
            self.transition("recommendations", info.mode == "hybrid")

    def started(self, kind):
        with self._lock:
            self._builds.setdefault(kind, {})["last_started"] = utc()

    def finished(self, kind, duration, failed):
        with self._lock:
            row = self._builds[kind]
            row.update(last_finished=utc(), last_seconds=duration,
                       total_seconds=row.get("total_seconds", 0) + duration)
            if failed:
                row["last_failed"] = row["last_finished"]
            self._counts[kind + ("_build_failed" if failed else "_built")] += 1

    def publication(self, candidate, accepted):
        kind = candidate.kind
        with self._lock:
            self._counts[kind + ("_published" if accepted else "_rejected")] += 1
            row = self._builds.setdefault(kind, {})
            row["last_published" if accepted else "last_rejected"] = utc()
        logger.info("model_published" if accepted else "model_publication_rejected",
                    extra=dict(kind=kind, generation=candidate.version.generation,
                               epoch=str(candidate.version.epoch)))

    def snapshot(self):
        with self._lock:
            return dict(counts=dict(self._counts), observed_health=dict(self._healthy),
                        builds={k: dict(v) for k, v in self._builds.items()})
