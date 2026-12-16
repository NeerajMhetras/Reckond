"""bounded_catalog_planning

Revision ID: e17c1c0a9ea6
Revises: 41c3f5ef9b24
Create Date: 2026-12-16 23:20:33.215185

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ENUM, JSONB


# revision identifiers, used by Alembic.
revision: str = 'e17c1c0a9ea6'
down_revision: Union[str, Sequence[str], None] = '41c3f5ef9b24'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ingestion_jobs", sa.Column("discovery_key", sa.String(64)))
    op.add_column("ingestion_jobs", sa.Column("reported_pages", sa.BigInteger))
    op.create_index("uq_managed_active_discovery", "ingestion_jobs", ["discovery_key"],
                    unique=True, postgresql_where=sa.text("status IN ('pending','running')"))
    op.create_table(
        "backfill_plans",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("media_type", ENUM("MOVIE", "SERIES", "BOOK", "GAME",
                                    name="mediatype", create_type=False), nullable=False),
        sa.Column("discovery_params", JSONB, nullable=False),
        sa.Column("period", sa.String(5), nullable=False),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("next_date", sa.Date),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("period IN ('month','year')", name="ck_plan_period"),
        sa.CheckConstraint("mode IN ('sample','exhaustive')", name="ck_plan_mode"),
    )
    op.create_table(
        "backfill_partitions",
        sa.Column("plan_id", sa.String(64), sa.ForeignKey("backfill_plans.id"), primary_key=True),
        sa.Column("start_date", sa.Date, primary_key=True),
        sa.Column("end_date", sa.Date, primary_key=True),
        sa.Column("job_id", sa.BigInteger, sa.ForeignKey("ingestion_jobs.id")),
        sa.Column("split", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.CheckConstraint("start_date <= end_date", name="ck_partition_dates"),
    )
    op.create_index("ix_backfill_partitions_job_id", "backfill_partitions", ["job_id"])


def downgrade() -> None:
    op.drop_table("backfill_partitions")
    op.drop_table("backfill_plans")
    op.drop_index("uq_managed_active_discovery", table_name="ingestion_jobs")
    op.drop_column("ingestion_jobs", "reported_pages")
    op.drop_column("ingestion_jobs", "discovery_key")
