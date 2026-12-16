"""Admission for scheduled and historical jobs under a transaction-scoped lock."""
import hashlib
import json

from sqlalchemy import func, select

from app.models.ingestion_job import IngestionJob as Job
from app.models.media.entertainment import Entertainment
from app.services.ingestion_job_service import IngestionJobService
from app.services.providers.tmdb_discovery import InvalidJob, validate

# Fixed across Python processes and releases. Released on commit or rollback.
ADMISSION_LOCK = 72321465125743


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def discovery_key(media, params):
    request = validate("TMDB", media, "discover", params)
    query = dict(request.query)
    if request.path.startswith("discover/"):
        query.setdefault("sort_by", "popularity.desc")
    if "with_genres" in query:
        query["with_genres"] = sorted(map(int, query["with_genres"].split(",")))
    return digest(["TMDB", media, "discover", request.path, query, request.first, request.last])


def acquire(db, *, wait):
    if db.get_bind().dialect.name != "postgresql":
        return True
    if wait:
        db.execute(select(func.pg_advisory_xact_lock(ADMISSION_LOCK)))
        return True
    return db.scalar(select(func.pg_try_advisory_xact_lock(ADMISSION_LOCK)))


class Admission:
    """Snapshot queue capacity after acquiring the shared producer lock."""

    def __init__(self, db, max_pending, max_active):
        self.db = db
        self.active = {}
        pending = managed = 0
        rows = db.execute(select(Job.id, Job.status, Job.discovery_key, Job.provider,
                                 Job.media_type, Job.job_type, Job.discovery_params)
                          .where(Job.status.in_(("pending", "running"))))
        for row in rows:
            pending += row.status == "pending"
            key = row.discovery_key
            if key:
                managed += 1
            elif row.provider == "TMDB" and row.job_type == "discover":
                # Also recognize active manual and pre-migration jobs.
                try:
                    key = discovery_key(row.media_type, row.discovery_params)
                except InvalidJob:
                    continue
            if key:
                self.active[key] = row.id
        self.capacity = min(max_pending - pending, max_active - managed)

    def admit(self, media, params, *, historical=False):
        key = discovery_key(media, params)
        if key in self.active:
            return self.active[key], False
        if historical:
            # Retain historical reuse, including exact jobs from before keys existed.
            previous = self.db.scalar(
                select(Job.id).where(
                    Job.status == "completed", Job.provider == "TMDB",
                    Job.media_type == media, Job.job_type == "discover",
                    (Job.discovery_key == key) |
                    (Job.discovery_key.is_(None) & (Job.discovery_params == params)),
                ).order_by(Job.id.desc()).limit(1)
            )
            if previous is not None:
                return previous, False
        if self.capacity <= 0:
            return None, False
        job = IngestionJobService.enqueue(self.db, "TMDB", media, "discover", params,
                                          discovery_key=key)
        self.active[key] = job.id
        self.capacity -= 1
        return job.id, True


def queue_stats(sessions):
    with sessions() as db:
        counts = dict.fromkeys(("pending", "running", "completed", "failed"), 0)
        counts["active_scheduled"] = 0
        rows = db.execute(select(Job.status, func.count(), func.count(Job.discovery_key))
                          .group_by(Job.status))
        for status, total, managed in rows:
            counts[status] = total
            if status in ("pending", "running"):
                counts["active_scheduled"] += managed
        return counts


def catalog_counts(sessions):
    provider, media = Entertainment.external_source, Entertainment.media_type
    with sessions() as db:
        rows = db.execute(select(provider, media, func.count()).group_by(provider, media)
                          .order_by(provider, media))
        return [dict(provider=p, media_type=m.value, count=n) for p, m, n in rows]
