from datetime import timezone

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.database.database import Base
from app.models.media.entertainment import MediaType


class UTCDateTime(sa.TypeDecorator):
    """Normalize TIMESTAMPTZ results even when PostgreSQL uses a local time zone."""
    impl = sa.DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Timestamp must include a UTC offset")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if dialect.name == "sqlite":
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class IngestionSchedule(Base):
    __tablename__ = "ingestion_schedules"

    id = sa.Column(sa.BigInteger, primary_key=True)
    name = sa.Column(sa.String(128), nullable=False, unique=True)
    provider = sa.Column(sa.String(50), nullable=False)
    media_type = sa.Column(sa.Enum(MediaType), nullable=False)
    job_type = sa.Column(sa.String(64), nullable=False)
    discovery_params = sa.Column(JSONB, nullable=False, server_default="{}")
    interval_seconds = sa.Column(sa.Integer, nullable=False)
    enabled = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    next_run_at = sa.Column(UTCDateTime(), nullable=False, server_default=sa.func.now())
    last_run_at = sa.Column(UTCDateTime())
    last_job_id = sa.Column(sa.BigInteger, sa.ForeignKey("ingestion_jobs.id", ondelete="SET NULL"))
    created_at = sa.Column(UTCDateTime(), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(UTCDateTime(), nullable=False, server_default=sa.func.now(),
                           onupdate=sa.func.now())

    __table_args__ = (
        sa.CheckConstraint("interval_seconds > 0", name="ck_schedule_interval"),
        sa.CheckConstraint("btrim(name) <> '' AND btrim(provider) <> '' AND btrim(job_type) <> ''",
                           name="ck_schedule_names"),
        sa.CheckConstraint("jsonb_typeof(discovery_params) = 'object'", name="ck_schedule_params"),
        sa.Index("ix_ingestion_schedules_due", "enabled", "next_run_at", "id"),
    )
