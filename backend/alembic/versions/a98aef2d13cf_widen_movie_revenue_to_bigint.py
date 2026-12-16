"""widen_movie_revenue_to_bigint

Revision ID: a98aef2d13cf
Revises: 0ded290d5ddc
Create Date: 2026-12-16 22:21:03.454727

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a98aef2d13cf'
down_revision: Union[str, Sequence[str], None] = '0ded290d5ddc'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "movie_details", "revenue",
        existing_type=sa.Integer(), type_=sa.BigInteger(), existing_nullable=True,
    )


def downgrade() -> None:
    # PostgreSQL rejects narrowing if any value exceeds the signed int32 range.
    op.alter_column(
        "movie_details", "revenue",
        existing_type=sa.BigInteger(), type_=sa.Integer(), existing_nullable=True,
    )
