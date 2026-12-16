"""Each call owns one transaction. Returned jobs are detached snapshots."""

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

    def __init__(self, sessions: sessionmaker = SessionLocal):
        self.sessions = sessions

    def create(self, provider: str, media_type: MediaType, job_type: str,
               discovery_params: dict | None = None, *, max_retries: int = 3) -> Job:
        job = Job(provider=provider.strip(), media_type=MediaType(media_type),
                  job_type=job_type.strip(), max_retries=max_retries,
                  discovery_params={} if discovery_params is None else discovery_params)
        with self.sessions(expire_on_commit=False) as db, db.begin():
            db.add(job)
            db.flush()
            db.refresh(job)
            return job

    def get(self, job_id: int) -> Job | None:
        with self.sessions() as db:
            return db.get(Job, job_id)

    def list_by_status(self, status: str) -> list[Job]:
        with self.sessions() as db:
            return list(db.scalars(select(Job).where(Job.status == status)
                                   .order_by(Job.created_at, Job.id)))

    @staticmethod
    def _claim_statement():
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
            return db.scalar(self._claim_statement())

    def _change(self, job: Job, expected: str, *conditions, **values) -> Job:
        # Check the persisted state and snapshot version in the write itself.
        statement = (
            update(Job)
            .where(Job.id == job.id, Job.version == job.version,
                   Job.status == expected, *conditions)
            .values(**values, updated_at=func.now(), version=Job.version + 1)
            .returning(Job)
        )
        with self.sessions(expire_on_commit=False) as db, db.begin():
            changed = db.scalar(statement)
            if changed is None:
                raise JobConflict(f"Job {job.id} cannot be updated at version {job.version}")
            return changed

    def update_progress(self, job: Job, *, cursor: dict, items_discovered: int,
                        items_imported: int, items_skipped: int) -> Job:
        """Replace checkpoint and absolute, monotonically increasing totals together."""
        return self._change(
            job, "running", Job.items_discovered <= items_discovered,
            Job.items_imported <= items_imported, Job.items_skipped <= items_skipped,
            cursor=cursor, items_discovered=items_discovered,
            items_imported=items_imported, items_skipped=items_skipped,
        )

    def complete(self, job: Job) -> Job:
        return self._change(job, "running", status="completed", completed_at=func.now())

    def fail(self, job: Job, error_message: str) -> Job:
        if not error_message.strip():
            raise ValueError("A failure requires an error message")
        return self._change(job, "running", status="failed",
                            error_message=error_message, completed_at=func.now())

    def requeue(self, job: Job) -> Job:
        return self._change(
            job, "failed", Job.retry_count < Job.max_retries,
            status="pending", retry_count=Job.retry_count + 1,
            error_message=None, started_at=None, completed_at=None,
        )
