"""persistent_ingestion_schedules

Revision ID: 41c3f5ef9b24
Revises: a98aef2d13cf
Create Date: 2026-12-16 23:12:30.901642

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ENUM, JSONB


# revision identifiers, used by Alembic.
revision: str = '41c3f5ef9b24'
down_revision: Union[str, Sequence[str], None] = 'a98aef2d13cf'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ingestion_schedules",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("name", sa.String(128), nullable=False, unique=True),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("media_type", ENUM("MOVIE", "SERIES", "BOOK", "GAME",
                                    name="mediatype", create_type=False), nullable=False),
        sa.Column("job_type", sa.String(64), nullable=False),
        sa.Column("discovery_params", JSONB, nullable=False, server_default="{}"),
        sa.Column("interval_seconds", sa.Integer, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_job_id", sa.BigInteger, sa.ForeignKey("ingestion_jobs.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("interval_seconds > 0", name="ck_schedule_interval"),
        sa.CheckConstraint("btrim(name) <> '' AND btrim(provider) <> '' AND btrim(job_type) <> ''",
                           name="ck_schedule_names"),
        sa.CheckConstraint("jsonb_typeof(discovery_params) = 'object'", name="ck_schedule_params"),
    )
    op.create_index("ix_ingestion_schedules_due", "ingestion_schedules",
                    ["enabled", "next_run_at", "id"])


def downgrade() -> None:
    op.drop_table("ingestion_schedules")
