"""Allow multiple roles in a single TMDB movie cast credit."""

from alembic import op
import sqlalchemy as sa


revision = "71c9276fb4be"
down_revision = "e17c1c0a9ea6"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("movie_cast", "character", existing_type=sa.String(255), type_=sa.Text())


def downgrade():
    # Reject even excess trailing spaces, which varchar assignment could discard.
    op.create_check_constraint(
        "ck_movie_cast_character_fits", "movie_cast", "char_length(character) <= 255"
    )
    op.alter_column("movie_cast", "character", existing_type=sa.Text(), type_=sa.String(255))
    op.drop_constraint("ck_movie_cast_character_fits", "movie_cast", type_="check")
