"""Compare the original lazy result graph and the optimized graph in fresh sessions."""
from datetime import date, datetime
from unittest.mock import patch

import pytest
from pydantic import TypeAdapter
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, raiseload

from app.benchmarks.metrics import sql_sample
from app.benchmarks.service import isolated_models
from app.models import (
    BookDetails, Entertainment, EntertainmentLog, GameDetails, Genre,
    Keyword, MovieCast, MovieCrew, MovieDetails, Person, Rating,
    SeriesCast, SeriesCrew, SeriesDetails, User,
)
from app.models.interactions.entertainment_log import LogAction
from app.models.media.entertainment import MediaType
from app.models.media.book.book import Author
from app.models.media.game.game import Platform
from app.models.media.series.series import SeriesType
from app.recommendation import recommender
from app.recommendation.cache import ITEMS, encode, decode
from app.recommendation.lifecycle import Published
from app.recommendation.result_loader import load_recommendation_media
from app.schemas.recommendation.recommendation import RecommendationResponse
from app.utils.media_serializer import build_media_response


@pytest.fixture
def engine(seed_tracking):
    db = create_engine("sqlite://")
    metadata = Entertainment.metadata
    try:
        metadata.create_all(db, tables=[
            t for t in metadata.tables.values() if not t.name.startswith(("ingestion_", "backfill_"))
        ])
        seed_tracking(db)
        yield db
    finally:
        db.dispose()


def title(i, kind):
    item = Entertainment(id=i, media_type=kind, title=f"Nebula voyage {i}",
                         release_date=date(2022, 1, 1), external_id=str(i), external_source="test")
    if kind == MediaType.MOVIE:
        item.movie_details = MovieDetails(runtime=112, revenue=2_800_000_000)
    elif kind == MediaType.SERIES:
        item.series_details = SeriesDetails(series_type=SeriesType.TV, number_of_seasons=3)
    elif kind == MediaType.BOOK:
        item.book_details = BookDetails(pages=340, authors=[Author(name=f"Author {i}")])
    else:
        item.game_details = GameDetails(platforms=[Platform(name=f"Platform {i}")])
    return item


def credits(item, count):
    movie = item.media_type == MediaType.MOVIE
    detail = item.movie_details if movie else item.series_details
    detail.genres = [Genre(external_id=item.id, name=f"Genre {item.id}")]
    detail.keywords = [Keyword(external_id=item.id, name=f"Keyword {item.id}")]
    for n in range(count):
        key = item.id * 10000 + n
        person = Person(external_id=key, name=f"Person {key}")
        if n % 2:
            detail.crew.append((MovieCrew if movie else SeriesCrew)(
                person=person, department="Production", job="Producer"))
        else:
            detail.cast.append((MovieCast if movie else SeriesCast)(
                person=person, character=None if n == 0 else "Guest", cast_order=n))


def lazy_load(db, ids):
    rows = db.query(Entertainment).filter(Entertainment.id.in_(ids)).all()
    return {row.id: row for row in rows}


def strict(db):
    @event.listens_for(db, "do_orm_execute")
    def forbid_unplanned_loads(state):
        if state.is_select and not state.is_relationship_load:
            state.statement = state.statement.options(raiseload("*"))


@pytest.mark.parametrize("kind", list(MediaType))
def test_serializer_equivalence_and_missing_details(engine, kind):
    with Session(engine) as db, db.begin():
        item = title(1, kind)
        if kind in (MediaType.MOVIE, MediaType.SERIES):
            credits(item, 6)
        db.add_all([item, Entertainment(id=2, title="Missing", media_type=kind)])

    with Session(engine) as db:
        expected = {i: build_media_response(obj) for i, obj in lazy_load(db, [1, 2]).items()}
    with Session(engine) as db:
        strict(db)
        with sql_sample(db.connection()) as retrieval:
            loaded = load_recommendation_media(db, [2, 1, 999])
        with sql_sample(db.connection()) as serialization:
            actual = {i: build_media_response(obj) for i, obj in loaded.items()}
        assert actual == expected
        rows = ITEMS.validate_python([{"media": media, "score": .5} for media in actual.values()],
                                     strict=True, extra="forbid")
        assert decode("test", encode("test", rows)) == rows
        assert actual[1]["details"] and actual[2]["details"] is None
        assert not serialization.patterns
        assert sum(retrieval.patterns.values()) <= 7
        assert load_recommendation_media(db, []) == {}


def seed_ranked(engine, kinds, people):
    with Session(engine) as db, db.begin():
        db.add(User(id=1, username="rated", email="r@example.test", password_hash="fixture"))
        db.add(Entertainment(id=100, title="Nebula", media_type=MediaType.MOVIE))
        db.add(Rating(user_id=1, entertainment_id=100, rating=9))
        screen = sum(k in (MediaType.MOVIE, MediaType.SERIES) for k in kinds)
        base, extra = divmod(people, screen)
        for i, kind in enumerate(kinds, 1):
            item = title(i, kind)
            if kind in (MediaType.MOVIE, MediaType.SERIES):
                credits(item, base + int(extra > 0))
                extra -= 1
            if i == len(kinds):
                item.description = "Nebula " * 200
            db.add(item)


def measure_hybrid(engine, limit):
    # Exclude model builds and use separate identity maps for each service call.
    with isolated_models(engine) as manager:
        manager.initialize()
        state = manager.capture()
        with Session(engine) as db, sql_sample(db.connection()) as before:
            with patch.object(recommender, "load_recommendation_media", lazy_load):
                expected = recommender.recommend_for_user(db, 1, limit, state=state)
        with Session(engine) as db, sql_sample(db.connection()) as after:
            strict(db)
            counts = {}

            def mark(name=None, **kwargs):
                assert not kwargs.get("fallback")
                counts[name] = sum(after.patterns.values())

            actual = recommender.recommend_for_user(db, 1, limit, state=state, _mark=mark)

    assert actual == expected
    adapter = TypeAdapter(list[RecommendationResponse])
    assert adapter.dump_json(adapter.validate_python(actual)) == adapter.dump_json(
        adapter.validate_python(expected))
    assert counts["media_serialization"] == counts["database_retrieval"]
    assert len(actual) == limit
    assert all(row["media"]["id"] != 100 for row in actual)
    return actual, sum(before.patterns.values()), sum(after.patterns.values())


@pytest.mark.parametrize("movies,people", [(5, 408), (8, 746)])
def test_people_lookup_scaling(engine, movies, people):
    kinds = [MediaType.MOVIE] * movies + [MediaType.SERIES] * (10 - movies)
    seed_ranked(engine, kinds, people)
    _, before, after = measure_hybrid(engine, 10)
    assert before >= people
    assert after <= 15
    print(f"{people} people: lazy={before}, eager={after}, serialization=0")


def test_mixed_hybrid_order_limit_and_count_growth(engine):
    kinds = list(MediaType)
    seed_ranked(engine, kinds, 4)
    results, _, small = measure_hybrid(engine, 4)
    assert results[0]["media"]["id"] == 4
    assert {row["media"]["media_type"] for row in results} == set(kinds)
    with Session(engine) as db, db.begin():
        for i in (1, 2):
            item = db.get(Entertainment, i)
            detail = item.movie_details if i == 1 else item.series_details
            cast, crew = (MovieCast, MovieCrew) if i == 1 else (SeriesCast, SeriesCrew)
            for n in range(100):
                person = Person(external_id=i * 1000 + n, name=f"Guest {n}")
                detail.cast.append(cast(person=person))
                detail.crew.append(crew(person=person))
    expanded, _, large = measure_hybrid(engine, 4)
    assert large <= small + 1 and large <= 17
    limited, _, _ = measure_hybrid(engine, 2)
    assert limited == expanded[:2]
    print(f"mixed: small={small}, expanded={large}, serialization=0")


def test_popularity_order_seen_items_and_query_bound(engine):
    with Session(engine) as db, db.begin():
        for uid in (1, 2):
            db.add(User(id=uid, username=f"user{uid}", email=f"{uid}@example.test", password_hash="fixture"))
        for i, kind in enumerate([*MediaType, MediaType.MOVIE], 1):
            item = title(i, kind)
            if kind in (MediaType.MOVIE, MediaType.SERIES):
                credits(item, 40)
            db.add(item)
            db.add(Rating(user_id=2, entertainment_id=i, rating=i + 5))
        watched = datetime(2025, 1, 1)
        db.add(EntertainmentLog(user_id=1, entertainment_id=5, action=LogAction.WATCHED,
                                logged_at=watched, created_at=watched, updated_at=watched))
    with Session(engine) as db:
        expected = [{"media": build_media_response(db.get(Entertainment, i)), "score": float(i + 5)}
                    for i in (4, 3, 2, 1)]
    with Session(engine) as db, sql_sample(db.connection()) as probe:
        strict(db)
        assert recommender.recommend_for_user(db, 1, 4, state=Published()) == expected
    count = sum(probe.patterns.values())
    assert count <= 20
    with Session(engine) as db:
        assert recommender.recommend_for_user(db, 1, 2, state=Published()) == expected[:2]
    print(f"mixed popularity: {count}")


def test_postgresql_mixed_hybrid(postgres_service):
    engine = postgres_service.sessions.kw["bind"]
    seed_ranked(engine, list(MediaType), 4)
    results, before, after = measure_hybrid(engine, 4)
    assert results[0]["media"]["id"] == 4
    assert after < before and after <= 17
