"""ingestion_worker_leases

Revision ID: 0ded290d5ddc
Revises: e4bb94016cc8
Create Date: 2026-12-16 21:51:01.752779

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0ded290d5ddc'
down_revision: Union[str, Sequence[str], None] = 'e4bb94016cc8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ingestion_jobs", sa.Column("worker_id", sa.String(128)))
    op.add_column("ingestion_jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
    op.create_index("ix_ingestion_jobs_lease", "ingestion_jobs", ["status", "lease_expires_at"])


def downgrade() -> None:
    op.drop_index("ix_ingestion_jobs_lease", table_name="ingestion_jobs")
    op.drop_column("ingestion_jobs", "lease_expires_at")
    op.drop_column("ingestion_jobs", "worker_id")
