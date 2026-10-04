from dataclasses import dataclass

import numpy as np
from scipy.sparse import csr_matrix
from sklearn.feature_extraction.text import TfidfVectorizer

from sqlalchemy.orm import Session

from app.recommendation.feature_builder import build_feature_text


from sqlalchemy.orm import selectinload

from app.models.media.entertainment import Entertainment
from app.models.media.movie.movie import MovieDetails
from app.models.media.series.series import SeriesDetails
from app.models.media.game.game import GameDetails
from app.models.media.book.book import BookDetails
from app.models.media.movie.cast import MovieCast
from app.models.media.movie.crew import MovieCrew
from app.models.media.series.cast import SeriesCast
from app.models.media.series.crew import SeriesCrew




@dataclass
class ContentModel:
    media_ids: list[int]
    media_id_to_index: dict[int, int]
    vectorizer: TfidfVectorizer
    tfidf_matrix: csr_matrix



def load_media_for_features(db: Session):
    return (
        db.query(Entertainment)
        .options(

            # -------------------------
            # Movies
            # -------------------------

            selectinload(
                Entertainment.movie_details
            ).selectinload(
                MovieDetails.genres
            ),

            selectinload(
                Entertainment.movie_details
            ).selectinload(
                MovieDetails.keywords
            ),

            selectinload(
                Entertainment.movie_details
            ).selectinload(
                MovieDetails.cast
            ).selectinload(
                MovieCast.person
            ),

            selectinload(
                Entertainment.movie_details
            ).selectinload(
                MovieDetails.crew
            ).selectinload(
                MovieCrew.person
            ),

            # -------------------------
            # Series
            # -------------------------

            selectinload(
                Entertainment.series_details
            ).selectinload(
                SeriesDetails.genres
            ),

            selectinload(
                Entertainment.series_details
            ).selectinload(
                SeriesDetails.keywords
            ),

            selectinload(
                Entertainment.series_details
            ).selectinload(
                SeriesDetails.cast
            ).selectinload(
                SeriesCast.person
            ),

            selectinload(
                Entertainment.series_details
            ).selectinload(
                SeriesDetails.crew
            ).selectinload(
                SeriesCrew.person
            ),

            # -------------------------
            # Books
            # -------------------------

            selectinload(
                Entertainment.book_details
            ).selectinload(
                BookDetails.authors
            ),

            # -------------------------
            # Games
            # -------------------------

            selectinload(
                Entertainment.game_details
            ).selectinload(
                GameDetails.platforms
            ),
        )
        .order_by(Entertainment.id)
        .all()
    )
import time


def build_content_model(db: Session) -> ContentModel:

	
    start = time.perf_counter()
    
    media_list = load_media_for_features(db)

    print(
        f"Loaded {len(media_list)} media in "
        f"{time.perf_counter() - start:.2f}s",
        flush=True
    )
    start = time.perf_counter()

    feature_texts = [
        build_feature_text(media)
        for media in media_list
    ]
    print(
        f"Built {len(feature_texts)} feature texts in "
        f"{time.perf_counter() - start:.2f}s",
        flush=True
    )

    media_ids = [
        media.id
        for media in media_list
    ]

    

    vectorizer = TfidfVectorizer(
        stop_words="english"
    )

    tfidf_matrix = vectorizer.fit_transform(feature_texts)

    media_id_to_index = {
        media_id: index
        for index, media_id in enumerate(media_ids)
    }

    return ContentModel(
        media_ids=media_ids,
        media_id_to_index=media_id_to_index,
        vectorizer=vectorizer,
        tfidf_matrix=tfidf_matrix,
    )