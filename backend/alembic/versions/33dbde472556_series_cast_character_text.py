"""Allow multiple roles in a single TMDB series cast credit."""

from alembic import op
import sqlalchemy as sa


revision = "33dbde472556"
down_revision = "71c9276fb4be"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("series_cast", "character", existing_type=sa.String(255), type_=sa.Text())


def downgrade():
    # Reject even excess trailing spaces, which varchar assignment could discard.
    op.create_check_constraint(
        "ck_series_cast_character_fits", "series_cast", "char_length(character) <= 255"
    )
    op.alter_column("series_cast", "character", existing_type=sa.Text(), type_=sa.String(255))
    op.drop_constraint("ck_series_cast_character_fits", "series_cast", type_="check")
