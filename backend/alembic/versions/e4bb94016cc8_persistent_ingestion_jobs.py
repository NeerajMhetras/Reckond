"""persistent ingestion jobs

Revision ID: e4bb94016cc8
Revises: a7f1c20d98b4
Create Date: 2026-12-16 21:16:03.925843

"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy.dialects.postgresql import ENUM, JSONB
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e4bb94016cc8'
down_revision: Union[str, Sequence[str], None] = 'a7f1c20d98b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ingestion_jobs",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("media_type", ENUM("MOVIE", "SERIES", "BOOK", "GAME", name="mediatype", create_type=False), nullable=False),
        sa.Column("job_type", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("discovery_params", JSONB, nullable=False, server_default="{}"),
        sa.Column("cursor", JSONB, nullable=False, server_default="{}"),
        sa.Column("items_discovered", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("items_imported", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("items_skipped", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("retry_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_retries", sa.Integer, nullable=False, server_default="3"),
        sa.Column("version", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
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
    op.create_index("ix_ingestion_jobs_queue", "ingestion_jobs", ["status", "created_at", "id"])


def downgrade() -> None:
    op.drop_table("ingestion_jobs")
