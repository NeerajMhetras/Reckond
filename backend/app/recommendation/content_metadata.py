"""Scalar projections for full-catalog content builds, independent of result loading."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    BookDetails, Entertainment, GameDetails, Genre, Keyword, MovieCast, MovieCrew,
    MovieDetails, Person, SeriesCast, SeriesCrew, SeriesDetails,
    movie_genres, movie_keywords, series_genres, series_keywords,
)
from app.models.media.book.book import Author, book_authors
from app.models.media.game.game import Platform, game_platforms
from app.recommendation.feature_builder import FeatureValues


# One row per title. Each detail table has a unique entertainment_id.
_BASE = (
    select(Entertainment.id, Entertainment.title, Entertainment.description,
           MovieDetails.id, SeriesDetails.id, SeriesDetails.series_type,
           SeriesDetails.animation_type, BookDetails.id, BookDetails.publisher,
           GameDetails.id)
    .select_from(Entertainment)
    .outerjoin(Entertainment.movie_details)
    .outerjoin(Entertainment.series_details)
    .outerjoin(Entertainment.book_details)
    .outerjoin(Entertainment.game_details)
    .order_by(Entertainment.id)
)

# Each query returns only (detail_id, name). Join a single collection at a
# time and retain every credit row, including repeated appearances by a person.
_MOVIE = (
    ("genres", select(movie_genres.c.movie_id, Genre.name).join_from(movie_genres, Genre)),
    ("keywords", select(movie_keywords.c.movie_id, Keyword.name).join_from(movie_keywords, Keyword)),
    ("cast", select(MovieCast.movie_id, Person.name).join(MovieCast.person)),
    ("crew", select(MovieCrew.movie_id, Person.name).join(MovieCrew.person)),
)
_SERIES = (
    ("genres", select(series_genres.c.series_id, Genre.name).join_from(series_genres, Genre)),
    ("keywords", select(series_keywords.c.series_id, Keyword.name).join_from(series_keywords, Keyword)),
    ("cast", select(SeriesCast.series_id, Person.name).join(SeriesCast.person)),
    ("crew", select(SeriesCrew.series_id, Person.name).join(SeriesCrew.person)),
)
_BOOK = (("authors", select(book_authors.c.book_id, Author.name).join_from(book_authors, Author)),)
_GAME = (("platforms", select(game_platforms.c.game_id, Platform.name).join_from(game_platforms, Platform)),)


def load_media_for_features(db: Session) -> list[FeatureValues]:
    """Stream each populated branch into the same ID-ordered feature rows."""
    rows = []
    movies, series, books, games = {}, {}, {}, {}
    # Bounded fetch buffers, including server-side cursors on PostgreSQL.
    options = {"yield_per": 2048}
    with db.execute(_BASE, execution_options=options) as result:
        for (media_id, title, description, movie_id, series_id, series_type,
             animation_type, book_id, publisher, game_id) in result:
            row = FeatureValues(media_id, title, description)
            rows.append(row)
            # Preserve the original detail precedence, even for inconsistent
            # records with multiple detail types or a mismatched media_type.
            if movie_id is not None:
                movies[movie_id] = row
            elif series_id is not None:
                series[series_id] = row
                row.series_type = series_type.value if series_type else None
                row.animation_type = animation_type.value if animation_type else None
            elif book_id is not None:
                books[book_id] = row
                row.publisher = publisher
            elif game_id is not None:
                games[game_id] = row

    for index, queries in ((movies, _MOVIE), (series, _SERIES), (books, _BOOK), (games, _GAME)):
        if not index:
            continue
        for attribute, query in queries:
            with db.execute(query, execution_options=options) as result:
                for detail_id, name in result:
                    row = index.get(detail_id)
                    if row is not None:
                        getattr(row, attribute).append(name)
    return rows
