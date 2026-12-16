import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.database.database import Base
from app.models.ingestion_schedule import UTCDateTime
from app.models.media.entertainment import MediaType


class BackfillPlan(Base):
    __tablename__ = "backfill_plans"

    id = sa.Column(sa.String(64), primary_key=True)
    media_type = sa.Column(sa.Enum(MediaType), nullable=False)
    discovery_params = sa.Column(JSONB, nullable=False)
    period = sa.Column(sa.String(5), nullable=False)
    mode = sa.Column(sa.String(10), nullable=False)
    next_date = sa.Column(sa.Date)
    created_at = sa.Column(UTCDateTime(), nullable=False, server_default=sa.func.now())

    __table_args__ = (
        sa.CheckConstraint("period IN ('month','year')", name="ck_plan_period"),
        sa.CheckConstraint("mode IN ('sample','exhaustive')", name="ck_plan_mode"),
    )


class BackfillPartition(Base):
    __tablename__ = "backfill_partitions"

    plan_id = sa.Column(sa.ForeignKey("backfill_plans.id"), primary_key=True)
    start_date = sa.Column(sa.Date, primary_key=True)
    end_date = sa.Column(sa.Date, primary_key=True)
    job_id = sa.Column(sa.ForeignKey("ingestion_jobs.id"), index=True)
    split = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())

    __table_args__ = (
        sa.CheckConstraint("start_date <= end_date", name="ck_partition_dates"),
    )
