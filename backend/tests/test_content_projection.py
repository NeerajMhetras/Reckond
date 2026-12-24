"""Independent reference for the pre-projection feature graph and weighting."""
from collections import Counter
from types import SimpleNamespace
from dataclasses import replace

import numpy as np
import pytest
from sklearn.feature_extraction.text import TfidfVectorizer
from sqlalchemy import create_engine, event, insert
from sqlalchemy.orm import Session, selectinload

from app.benchmarks.metrics import Stages, sql_sample
from app.benchmarks.service import isolated_models
from app.models import (
    BookDetails, Entertainment, GameDetails, Genre, Keyword, MovieCast, MovieCrew,
    MovieDetails, Person, Rating, SeriesCast, SeriesCrew, SeriesDetails, User,
)
from app.models.media.book.book import Author
from app.models.media.entertainment import MediaType
from app.models.media.game.game import Platform
from app.models.media.series.series import AnimationType, SeriesType
from app.recommendation import content_engine as engine
from app.recommendation import recommender
from app.recommendation.content_metadata import load_media_for_features
from app.recommendation.lifecycle import build_candidate
from app.recommendation.feature_builder import build_feature_text


@pytest.fixture
def database(seed_tracking):
    db = create_engine("sqlite://")
    metadata = Entertainment.metadata
    try:
        metadata.create_all(db, tables=[
            t for t in metadata.tables.values()
            if not t.name.startswith(("ingestion_", "backfill_"))
        ])
        seed_tracking(db)
        yield db
    finally:
        db.dispose()


def original_graph(db):
    options = []
    for branch, model, cast, crew in (
        (Entertainment.movie_details, MovieDetails, MovieCast, MovieCrew),
        (Entertainment.series_details, SeriesDetails, SeriesCast, SeriesCrew),
    ):
        root = selectinload(branch)
        options.extend([
            root.selectinload(model.genres), root.selectinload(model.keywords),
            root.selectinload(model.cast).selectinload(cast.person),
            root.selectinload(model.crew).selectinload(crew.person),
        ])
    return db.query(Entertainment).options(
        *options,
        selectinload(Entertainment.book_details).selectinload(BookDetails.authors),
        selectinload(Entertainment.game_details).selectinload(GameDetails.platforms),
    ).order_by(Entertainment.id).all()


def original_text(media):
    # Deliberately do not share code with the new renderer.
    parts = []

    def add(value, count):
        if value:
            parts.extend([value] * count)

    add(media.title, 2)
    add(media.description, 1)
    screen = media.movie_details or media.series_details
    if screen:
        for genre in screen.genres:
            add(genre.name, 3)
        for keyword in screen.keywords:
            add(keyword.name, 2)
        for credit in screen.cast:
            if credit.person:
                add(credit.person.name, 2)
        for credit in screen.crew:
            if credit.person:
                add(credit.person.name, 3)
        if not media.movie_details:
            if screen.series_type:
                add(screen.series_type.value, 2)
            if screen.animation_type:
                add(screen.animation_type.value, 2)
    elif media.book_details:
        for author in media.book_details.authors:
            add(author.name, 3)
        add(media.book_details.publisher, 1)
    elif media.game_details:
        for platform in media.game_details.platforms:
            add(platform.name, 1)
    return " ".join(parts).lower()


def seed(database):
    shared = Person(external_id=1, name="Zoë 東京")
    another = Person(external_id=2, name="Νίκος")
    same_name = Person(external_id=3, name="Zoë 東京")
    genres = [Genre(external_id=1, name="Science fiction"), Genre(external_id=2, name="Drama")]
    keywords = [Keyword(external_id=1, name="Café"), Keyword(external_id=2, name="Orbit")]
    movie = MovieDetails(id=35, genres=genres, keywords=keywords, runtime=144, cast=[
        MovieCast(person=shared, character="First"), MovieCast(person=another),
        MovieCast(person=shared, character="Second"), MovieCast(person=same_name),
    ], crew=[MovieCrew(person=shared, job="Writer"), MovieCrew(person=shared, job="Director")])
    series = SeriesDetails(id=35, series_type=SeriesType.ANIMATED, animation_type=AnimationType.ANIME,
                           genres=genres, keywords=keywords, cast=[SeriesCast(person=shared)],
                           crew=[SeriesCrew(person=another), SeriesCrew(person=another)])
    records = [
        Entertainment(id=77, title="Orbit", media_type=MediaType.GAME,
                      game_details=GameDetails(platforms=[Platform(name="Console"), Platform(name="PC")])),
        Entertainment(id=11, title="The Café", description="An orbit", media_type=MediaType.MOVIE,
                      movie_details=movie, language="unusedlanguage"),
        Entertainment(id=24, title="星空", description="Café", media_type=MediaType.SERIES,
                      series_details=series),
        Entertainment(id=18, title="القمر", description="", media_type=MediaType.BOOK,
                      book_details=BookDetails(publisher="Éditions", authors=[
                          Author(name="Ada Lovelace"), Author(name="María")])),
        Entertainment(id=81, title="Twin", media_type=MediaType.MOVIE),
        Entertainment(id=83, title="Twin", media_type=MediaType.BOOK, book_details=BookDetails()),
        Entertainment(id=55, title="Drama", media_type=MediaType.SERIES,
                      series_details=SeriesDetails(series_type=SeriesType.TV)),
        Entertainment(id=98, title="Space", media_type=MediaType.GAME, game_details=GameDetails()),
        # Preserve the original branch selection even if the declared type disagrees.
        Entertainment(id=99, title="Mismatch", media_type=MediaType.BOOK,
                      movie_details=MovieDetails(), book_details=BookDetails(publisher="Excluded")),
    ]
    with Session(database) as db, db.begin():
        db.add_all(records)
        for uid in range(1, 5):
            db.add(User(id=uid, username=f"user{uid}", email=f"{uid}@example.test", password_hash="fixture"))
            for item, rating in [(11, 10), (18, 2), (24, 9)]:
                if uid != 1 or item != 24:
                    db.add(Rating(user_id=uid, entertainment_id=item, rating=rating))


def reference(database):
    with Session(database) as db:
        media = original_graph(db)
        ids = [item.id for item in media]
        texts = [original_text(item) for item in media]
        assert texts == [build_feature_text(item) for item in media]
    vectorizer = TfidfVectorizer(stop_words="english")
    matrix = vectorizer.fit_transform(texts)
    return texts, engine.ContentModel(ids, {mid: i for i, mid in enumerate(ids)}, vectorizer, matrix)


def assert_sparse_equal(a, b):
    assert a.shape == b.shape and a.nnz == b.nnz
    difference = (a - b).tocsr()
    np.testing.assert_allclose(difference.data, 0, atol=1e-12)


def check_equivalence(database):
    seed(database)
    texts, old = reference(database)
    with Session(database) as db:
        values = load_media_for_features(db)
        assert not db.identity_map
    timer = Stages()
    new = build_candidate(database, "content", _mark=timer).model
    assert set(timer.elapsed) == {"metadata_load", "features", "tfidf"}
    assert [row.id for row in values] == old.media_ids == list(new.media_ids)
    assert new.media_id_to_index == old.media_id_to_index
    analyze = old.vectorizer.build_analyzer()
    for row, text in zip(values, texts, strict=True):
        assert Counter(row.text().split()) == Counter(text.split())
        assert Counter(analyze(row.text())) == Counter(analyze(text))
        for collection in (row.genres, row.keywords, row.cast, row.crew, row.authors, row.platforms):
            collection.reverse()
    assert Counter(analyze(texts[0]))["zoë"] == 12
    assert "excluded" not in texts[-1] and "unusedlanguage" not in texts[0]
    shuffled = TfidfVectorizer(stop_words="english")
    reversed_matrix = shuffled.fit_transform([row.text() for row in values])
    assert new.vectorizer.vocabulary_ == old.vectorizer.vocabulary_ == shuffled.vocabulary_
    np.testing.assert_allclose(new.vectorizer.idf_, old.vectorizer.idf_, atol=1e-12, rtol=0)
    np.testing.assert_allclose(shuffled.idf_, old.vectorizer.idf_, atol=1e-12, rtol=0)
    assert_sparse_equal(new.tfidf_matrix, old.tfidf_matrix)
    assert_sparse_equal(reversed_matrix, old.tfidf_matrix)

    ratings = [SimpleNamespace(entertainment_id=i, rating=r)
               for i, r in [(11, 10), (18, 2), (24, 5), (999, 10)]]
    assert_sparse_equal(engine.build_user_preference_vector(old, ratings),
                        engine.build_user_preference_vector(new, ratings))
    np.testing.assert_allclose(engine.get_content_scores(old, ratings),
                               engine.get_content_scores(new, ratings), atol=1e-12, rtol=0)
    for model in (old, new):
        assert engine.get_content_scores(model, []) is None

    def recommendations(model):
        with Session(database) as db:
            return recommender.recommend_for_user(db, user_id=1, limit=10,
                state=replace(state, content=replace(state.content, model=model)))

    with isolated_models(database) as manager:
        manager.initialize()
        state = manager.capture()
        before, after = recommendations(old), recommendations(new)
    assert len(after) == len(before) == 7
    assert [row["media"]["id"] for row in after] == [row["media"]["id"] for row in before]
    scores = {r["media"]["id"]: r["score"] for r in after}
    assert scores[81] == scores[83]  # identical features, preserve existing tie order
    np.testing.assert_allclose([r["score"] for r in before], [r["score"] for r in after],
                               atol=1e-12, rtol=0)


def test_mixed_feature_matrix_and_ranking_equivalence(database):
    check_equivalence(database)


def test_postgresql_projection_equivalence(postgres_service):
    check_equivalence(postgres_service.sessions.kw["bind"])


def test_empty_catalog(database):
    with Session(database) as db:
        rows = load_media_for_features(db)
        assert rows == original_graph(db) == []
    with pytest.raises(ValueError, match="empty vocabulary"):
        engine.build_content_model(rows)


def test_projection_scaling(database):
    seed(database)

    def counts():
        with Session(database) as db, sql_sample(db.connection()) as old:
            original_graph(db)
        with Session(database) as db, sql_sample(db.connection()) as new:
            @event.listens_for(db, "loaded_as_persistent")
            def no_orm_objects(session, obj):
                pytest.fail(f"Unexpected ORM object: {type(obj).__name__}")

            rows = load_media_for_features(db)
        print(f"titles={len(rows)}, first movie cast={len(rows[0].cast)}, "
              f"ORM={sum(old.patterns.values())}, projected={sum(new.patterns.values())}")
        return rows, sum(old.patterns.values()), sum(new.patterns.values())

    _, old_small, small = counts()
    with database.begin() as conn:
        conn.execute(insert(Person), [dict(id=i, name=f"Actor {i}", external_id=i)
                                      for i in range(100, 4200)])
        conn.execute(insert(MovieCast), [dict(movie_id=35, person_id=i) for i in range(100, 4200)])
    rows, old_large, large = counts()
    assert len(rows[0].cast) == 4104
    assert old_large > old_small and large == small
    with database.begin() as conn:
        ids = range(100, 5301)
        conn.execute(insert(Entertainment), [dict(id=i, title="Title", media_type=MediaType.MOVIE)
                                              for i in ids])
        conn.execute(insert(MovieDetails), [dict(id=i, entertainment_id=i) for i in ids])
    rows, old_catalog, catalog = counts()
    assert len(rows) == 5210 and rows[-1].id == 5300
    assert old_catalog > old_large and catalog == small <= 12
