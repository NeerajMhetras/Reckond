"""Include media type in external media identity.

Revision ID: a7f1c20d98b4
Revises: dc4eb3b2816f
"""
from alembic import op

revision = "a7f1c20d98b4"
down_revision = "dc4eb3b2816f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("uq_entertainment_external_source_id", "entertainment", type_="unique")
    op.create_unique_constraint(
        "uq_entertainment_source_type_id", "entertainment",
        ["external_source", "media_type", "external_id"],
    )


def downgrade() -> None:
    # PostgreSQL rejects this safely if cross-type identities now collide.
    op.drop_constraint("uq_entertainment_source_type_id", "entertainment", type_="unique")
    op.create_unique_constraint(
        "uq_entertainment_external_source_id", "entertainment",
        ["external_source", "external_id"],
    )
