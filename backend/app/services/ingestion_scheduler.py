"""Persistent schedules enqueue ordinary jobs. No provider calls run here."""
import logging
from datetime import timedelta, timezone

from sqlalchemy import func, select

from app.database.database import SessionLocal
from app.models.ingestion_schedule import IngestionSchedule as Schedule, UTCDateTime
from app.core.config import settings
from app.services.ingestion_queue import Admission, acquire
from app.services.ingestion_backfill import Backfills, windows
from app.services.providers.tmdb_discovery import InvalidJob, validate

log = logging.getLogger(__name__)


def utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamp must include a UTC offset")
    return value.astimezone(timezone.utc)


class IngestionScheduler:
    def __init__(self, sessions=SessionLocal, *, max_pending=settings.INGESTION_MAX_PENDING,
                 max_active=settings.INGESTION_MAX_ACTIVE):
        if any(type(n) is not int or n < 0 for n in (max_pending, max_active)):
            raise ValueError("Queue limits must be nonnegative integers")
        self.max_pending = max_pending
        self.max_active = max_active
        self.sessions = sessions

    def create(self, name, media_type, params, interval_seconds, *, next_run_at=None, enabled=True):
        validate("TMDB", media_type, "discover", params)
        if not 1 <= len(name.strip()) <= 128:
            raise ValueError("Expected a schedule name of 1 to 128 characters")
        if type(interval_seconds) is not int or not 1 <= interval_seconds <= 2147483647:
            raise ValueError("Expected a positive integer interval in seconds")
        schedule = Schedule(
            name=name.strip(), provider="TMDB", media_type=media_type, job_type="discover",
            discovery_params=params, interval_seconds=interval_seconds, enabled=enabled,
            next_run_at=utc(next_run_at) if next_run_at is not None else func.now(),
        )
        with self.sessions(expire_on_commit=False) as db, db.begin():
            db.add(schedule)
            db.flush()
            db.refresh(schedule)
            return schedule

    def list_schedules(self):
        with self.sessions() as db:
            return db.scalars(select(Schedule).order_by(Schedule.name)).all()

    def set_enabled(self, name, enabled):
        with self.sessions(expire_on_commit=False) as db, db.begin():
            schedule = db.scalar(select(Schedule).where(Schedule.name == name).with_for_update())
            if schedule is None:
                raise ValueError("Unknown schedule")
            schedule.enabled = enabled
            db.flush()
            db.refresh(schedule)
            return schedule

    def run_once(self, now=None):
        """Coalesce missed intervals and avoid overlap with the last active job."""
        with self.sessions(expire_on_commit=False) as db, db.begin():
            if not acquire(db, wait=False):
                return []
            current = utc(now) if now is not None else db.scalar(select(func.now(type_=UTCDateTime())))
            due = db.scalars(
                select(Schedule).where(Schedule.enabled.is_(True), Schedule.next_run_at <= current)
                .order_by(Schedule.next_run_at, Schedule.id).limit(100)
                .with_for_update(skip_locked=True)
            ).all()
            if not due:
                return []
            queue = Admission(db, self.max_pending, self.max_active)
            ids = []
            for schedule in due:
                try:
                    validate(schedule.provider, schedule.media_type, schedule.job_type,
                             schedule.discovery_params)
                except InvalidJob:
                    log.error("Disabling invalid schedule %s", schedule.id)
                    schedule.enabled = False
                    continue
                job_id, created = queue.admit(schedule.media_type, schedule.discovery_params)
                if job_id is None:
                    # Leave the original due time intact until there is capacity.
                    continue
                interval = timedelta(seconds=schedule.interval_seconds)
                missed = (current - schedule.next_run_at) // interval
                schedule.next_run_at += interval * (missed + 1)
                if schedule.last_job_id != job_id:
                    schedule.last_run_at = current
                    schedule.last_job_id = job_id
                if created:
                    ids.append(job_id)
            return ids

    def backfill(self, media_type, params, period, *, dry_run=False, mode="sample",
                 limit=settings.INGESTION_BACKFILL_BATCH):
        plans = Backfills(self.sessions, self.max_pending, self.max_active)
        if dry_run:
            return plans.preview(media_type, params, period, mode)
        return plans.submit(media_type, params, period, mode, limit)["enqueued"]
