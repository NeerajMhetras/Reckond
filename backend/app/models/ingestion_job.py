import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.database.database import Base
from app.models.media.entertainment import MediaType


class IngestionJob(Base):
    __tablename__ = "ingestion_jobs"

    id = sa.Column(sa.BigInteger, primary_key=True)
    provider = sa.Column(sa.String(50), nullable=False)
    media_type = sa.Column(sa.Enum(MediaType), nullable=False)
    job_type = sa.Column(sa.String(64), nullable=False)
    status = sa.Column(sa.String(16), nullable=False, server_default="pending")
    discovery_params = sa.Column(JSONB, nullable=False, server_default="{}")
    discovery_key = sa.Column(sa.String(64))
    reported_pages = sa.Column(sa.BigInteger)
    cursor = sa.Column(JSONB, nullable=False, server_default="{}")
    items_discovered = sa.Column(sa.BigInteger, nullable=False, server_default="0")
    items_imported = sa.Column(sa.BigInteger, nullable=False, server_default="0")
    items_skipped = sa.Column(sa.BigInteger, nullable=False, server_default="0")
    retry_count = sa.Column(sa.Integer, nullable=False, server_default="0")
    max_retries = sa.Column(sa.Integer, nullable=False, server_default="3")
    version = sa.Column(sa.BigInteger, nullable=False, server_default="0")
    worker_id = sa.Column(sa.String(128))
    lease_expires_at = sa.Column(sa.DateTime(timezone=True))
    error_message = sa.Column(sa.Text)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    started_at = sa.Column(sa.DateTime(timezone=True))
    completed_at = sa.Column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.Index("uq_managed_active_discovery", "discovery_key", unique=True,
                 postgresql_where=sa.text("status IN ('pending','running')"),
                 sqlite_where=sa.text("status IN ('pending','running')")),
        sa.Index("ix_ingestion_jobs_lease", "status", "lease_expires_at"),
        sa.Index("ix_ingestion_jobs_queue", "status", "created_at", "id"),
        sa.CheckConstraint("btrim(provider) <> '' AND btrim(job_type) <> ''", name="ck_job_names"),
        sa.CheckConstraint("status IN ('pending','running','completed','failed')", name="ck_job_status"),
        sa.CheckConstraint(
            "jsonb_typeof(discovery_params) = 'object' AND jsonb_typeof(cursor) = 'object'",
            name="ck_job_json_objects",
        ),
        sa.CheckConstraint(
            "items_discovered >= 0 AND items_imported >= 0 AND items_skipped >= 0",
            name="ck_job_counts",
        ),
        sa.CheckConstraint("retry_count BETWEEN 0 AND max_retries AND version >= 0", name="ck_job_retry"),
    )
