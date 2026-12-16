"""Query-local loading for the relationships used by build_media_response."""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.models import (
    BookDetails, Entertainment, GameDetails, MovieCast, MovieCrew, MovieDetails,
    SeriesCast, SeriesCrew, SeriesDetails,
)


# Detail foreign keys are unique. Outer joins preserve titles without details.
# Each collection gets its own batch, and each credit joins just one person.
_RESPONSE_LOADS = (
    joinedload(Entertainment.movie_details).options(
        selectinload(MovieDetails.genres),
        selectinload(MovieDetails.keywords),
        selectinload(MovieDetails.cast).joinedload(MovieCast.person),
        selectinload(MovieDetails.crew).joinedload(MovieCrew.person),
    ),
    joinedload(Entertainment.series_details).options(
        selectinload(SeriesDetails.genres),
        selectinload(SeriesDetails.keywords),
        selectinload(SeriesDetails.cast).joinedload(SeriesCast.person),
        selectinload(SeriesDetails.crew).joinedload(SeriesCrew.person),
    ),
    joinedload(Entertainment.book_details).selectinload(BookDetails.authors),
    joinedload(Entertainment.game_details).selectinload(GameDetails.platforms),
)


def load_recommendation_media(db: Session, media_ids: Sequence[int]) -> dict[int, Entertainment]:
    """Load only the final IDs. Callers retain their own score and rank order."""
    if not media_ids:
        return {}
    statement = select(Entertainment).where(Entertainment.id.in_(media_ids)).options(*_RESPONSE_LOADS)
    return {item.id: item for item in db.scalars(statement)}
