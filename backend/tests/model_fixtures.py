"""Small committed recommendation fixture for lifecycle and refresh tests."""
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.models import Entertainment, Rating, User
from app.models.media.entertainment import MediaType
from app.models.recommendation_generation import RecommendationUserGeneration as Account
from app.models.recommendation_generation import RecommendationGeneration as Counter


@pytest.fixture
def database(tmp_path, seed_tracking):
    engine = sa.create_engine(f"sqlite:///{tmp_path}/models.db")
    metadata = Entertainment.metadata
    metadata.create_all(engine, tables=[t for t in metadata.tables.values()
                                       if not t.name.startswith(("ingestion_", "backfill_"))])
    seed_tracking(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def populate(db):
    for uid in range(1, 6):
        db.add(User(id=uid, username=f"user{uid}", email=f"{uid}@example.org", password_hash="x"))
    for mid, title in enumerate(["Cosmos", "Forest", "Cosmos", "Forest", "Cosmos Forest"], 1):
        db.add(Entertainment(id=mid, title=title, media_type=MediaType.MOVIE))
    db.flush()
    if db.get_bind().dialect.name == "sqlite":
        for uid in range(1, 6):
            db.add(Account(user_id=uid, account_revision=uuid4(), preference_generation=1))
    for uid in range(1, 5):
        for mid, score in [(1, 10), (2, 1), (3, 9)]:
            if uid != 1 or mid != 3:
                db.add(Rating(user_id=uid, entertainment_id=mid, rating=score))


def advance(engine, source):
    with engine.begin() as connection:
        connection.execute(sa.update(Counter).where(Counter.name == source)
                           .values(generation=Counter.generation + 1))
