"""Writes own a transaction unless passed an explicit session. Returned jobs are detached snapshots."""

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.orm import sessionmaker

from app.database.database import SessionLocal
from app.models.ingestion_job import IngestionJob as Job
from app.models.media.entertainment import MediaType


class JobConflict(Exception):
    """The job is missing, stale, or ineligible for the requested change."""


class IngestionJobService:
    """Pass the latest returned snapshot to each write.

    A JobConflict ends the caller's attempt. Refreshing and retrying a stale
    write could overwrite progress belonging to another worker.
    """

    def __init__(self, sessions: sessionmaker = SessionLocal, *,
                 worker_id: str | None = None, lease_seconds: int = 90):
        if lease_seconds < 3:
            raise ValueError("Lease must be at least three seconds")
        if worker_id is not None and (not worker_id.strip() or len(worker_id) > 128):
            raise ValueError("Worker ID must contain 1 to 128 characters")
        self.worker_id = worker_id or str(uuid4())
        self.lease_seconds = lease_seconds
        self.sqlite = sessions.kw["bind"].dialect.name == "sqlite"
        self.sessions = sessions

    def create(self, provider: str, media_type: MediaType, job_type: str,
               discovery_params: dict | None = None, *, max_retries: int = 3) -> Job:
        with self.sessions(expire_on_commit=False) as db, db.begin():
            return self.enqueue(db, provider, media_type, job_type, discovery_params,
                                max_retries=max_retries)

    @staticmethod
    def enqueue(db, provider, media_type, job_type, discovery_params, *, max_retries=3, discovery_key=None):
        """Flush a job inside the caller's scheduling or creation transaction."""
        job = Job(discovery_key=discovery_key, provider=provider.strip(), media_type=MediaType(media_type),
                  job_type=job_type.strip(), max_retries=max_retries,
                  discovery_params={} if discovery_params is None else discovery_params)
        db.add(job)
        db.flush()
        return job

    def get(self, job_id: int) -> Job | None:
        with self.sessions() as db:
            return db.get(Job, job_id)

    def list_by_status(self, status: str) -> list[Job]:
        with self.sessions() as db:
            return list(db.scalars(select(Job).where(Job.status == status)
                                   .order_by(Job.created_at, Job.id)))

    def _now(self):
        return func.now() if self.sqlite else func.clock_timestamp()

    def _expiry(self):
        if self.sqlite:
            return func.datetime("now", f"+{self.lease_seconds} seconds")
        return self._now() + timedelta(seconds=self.lease_seconds)

    @staticmethod
    def _claim_statement(worker_id="manual", expiry=None):
        candidate = (
            select(Job.id)
            .where(Job.status == "pending")
            .order_by(Job.created_at, Job.id)
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        return (
            update(Job)
            .where(Job.id == candidate, Job.status == "pending")
            .values(
                status="running",
                worker_id=worker_id,
                lease_expires_at=expiry if expiry is not None else func.now() + timedelta(seconds=90),
                started_at=func.now(),
                updated_at=func.now(),
                version=Job.version + 1,
            )
            .returning(Job)
            .execution_options(synchronize_session=False)
        )

    def claim_next(self) -> Job | None:
        """Commit the oldest unlocked claim before handing it to the caller."""
        with self.sessions(expire_on_commit=False) as db, db.begin():
            return db.scalar(self._claim_statement(self.worker_id, self._expiry()))

    def _change(self, job: Job, expected: str, *conditions, db=None, recovery=False, **values) -> Job:
        if expected == "running" and not recovery:
            conditions += (Job.worker_id == self.worker_id, Job.lease_expires_at > self._now())
            if "status" not in values:
                values["lease_expires_at"] = self._expiry()
        if "status" in values:
            values.update(worker_id=None, lease_expires_at=None)
        statement = (
            update(Job)
            .where(Job.id == job.id, Job.version == job.version,
                   Job.status == expected, *conditions)
            .values(**values, updated_at=func.now(), version=Job.version + 1)
            .returning(Job)
        )
        if db is None:
            with self.sessions(expire_on_commit=False) as session, session.begin():
                return self._execute(session, statement, job)
        return self._execute(db, statement, job)

    @staticmethod
    def _execute(db, statement, job):
        changed = db.scalar(statement.execution_options(
            synchronize_session=False, populate_existing=True
        ))
        if changed is None:
            raise JobConflict(f"Job {job.id} cannot be updated at version {job.version}")
        return changed

    def heartbeat(self, job: Job) -> Job:
        return self._change(job, "running")

    def release(self, job: Job) -> Job:
        return self._change(job, "running", status="pending", started_at=None)

    def fail_attempt(self, job: Job, message: str, *, retry: bool) -> Job:
        """Record failure and optional retry atomically."""
        with self.sessions(expire_on_commit=False) as db, db.begin():
            failed = self.fail(job, message, db=db)
            if retry and failed.retry_count < failed.max_retries:
                return self.requeue(failed, db=db, preserve_error=True)
            return failed

    def recover_expired(self) -> int:
        # NULL leases are legacy running jobs from before the lease migration.
        expired = Job.lease_expires_at.is_(None) | (Job.lease_expires_at <= self._now())
        with self.sessions(expire_on_commit=False) as db, db.begin():
            jobs = db.scalars(
                select(Job).where(Job.status == "running", expired)
                .order_by(Job.lease_expires_at, Job.id).limit(100)
                .with_for_update(skip_locked=True)
            ).all()
            for job in jobs:
                failed = self._change(
                    job, "running", expired, recovery=True, db=db, status="failed",
                    error_message="Worker lease expired", completed_at=func.now(),
                )
                if failed.retry_count < failed.max_retries:
                    self.requeue(failed, db=db, preserve_error=True)
            return len(jobs)

    def update_progress(self, job: Job, *, cursor: dict, items_discovered: int,
                        items_imported: int, items_skipped: int, db=None, reported_pages=None) -> Job:
        """Replace checkpoint and absolute, monotonically increasing totals together."""
        return self._change(
            job, "running", Job.items_discovered <= items_discovered,
            Job.items_imported <= items_imported, Job.items_skipped <= items_skipped,
            db=db, cursor=cursor, items_discovered=items_discovered,
            reported_pages=reported_pages if reported_pages is not None else job.reported_pages,
            items_imported=items_imported, items_skipped=items_skipped,
        )

    def complete(self, job: Job) -> Job:
        return self._change(job, "running", status="completed", error_message=None,
                            completed_at=func.now())

    def fail(self, job: Job, error_message: str, *, db=None) -> Job:
        if not error_message.strip():
            raise ValueError("A failure requires an error message")
        return self._change(job, "running", db=db, status="failed",
                            error_message=error_message, completed_at=func.now())

    def requeue(self, job: Job, *, db=None, preserve_error=False) -> Job:
        return self._change(
            job, "failed", Job.retry_count < Job.max_retries,
            db=db, status="pending", retry_count=Job.retry_count + 1,
            error_message=job.error_message if preserve_error else None,
            started_at=None, completed_at=None,
        )
