"""Snapshot utilities and independent-session PostgreSQL tests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models.media.entertainment import Entertainment, MediaType
from app.models.recommendation_generation import (
    RecommendationGeneration, RecommendationTrackingEpoch, RecommendationUserGeneration,
)
from app.models.user.user import User
from app.recommendation.generations import (
    InvalidGenerationState, combined_snapshot, global_snapshot, tracking_epoch, user_snapshot,
)
from app.services.ingestion_job_service import IngestionJobService, JobConflict
from app.services.ingestion_worker import IngestionWorker


def test_snapshot_utilities_no_writes():
    engine = sa.create_engine("sqlite://")
    for model in (User, RecommendationGeneration, RecommendationTrackingEpoch, RecommendationUserGeneration):
        model.__table__.create(engine)
    epoch, revision = uuid4(), uuid4()
    with Session(engine) as db:
        with pytest.raises(InvalidGenerationState, match="epoch"):
            tracking_epoch(db)
        db.add(RecommendationTrackingEpoch(singleton=True, epoch=epoch))
        db.add(User(id=1, username="u", email="u", password_hash="x"))
        db.add_all(RecommendationGeneration(name=name, generation=i)
                   for i, name in enumerate(("catalog", "content", "ratings"), 1))
        db.commit()
        with pytest.raises(InvalidGenerationState, match="preference"):
            combined_snapshot(db, 1)
        with pytest.raises(InvalidGenerationState, match="Account"):
            user_snapshot(db, 2)
        db.add(RecommendationUserGeneration(user_id=1, account_revision=revision))
        db.commit()
        statements = []
        sa.event.listen(engine, "before_cursor_execute", lambda conn, cur, stmt, *args: statements.append(stmt))
        state = combined_snapshot(db, 1)
        assert len(statements) == 1 and statements[0].startswith("SELECT")
        assert state.generations == global_snapshot(db)
        assert state.generations.epoch == tracking_epoch(db) == epoch
        assert state.user == user_snapshot(db, 1)
        assert state.user.account_revision == revision
        assert state.generations.ratings_generation == 3
        db.execute(sa.delete(RecommendationGeneration).where(RecommendationGeneration.name == "catalog"))
        with pytest.raises(InvalidGenerationState, match="catalog"):
            global_snapshot(db)


def parallel(functions):
    start = Barrier(len(functions), timeout=10)

    def invoke(function):
        start.wait()
        return function()

    with ThreadPoolExecutor(max_workers=len(functions)) as pool:
        return list(pool.map(invoke, functions))


def page(jobs, external_id):
    job = jobs.create("TMDB", MediaType.MOVIE, "discover")
    claimed = jobs.claim_next()
    assert claimed.id == job.id
    worker = IngestionWorker(jobs, None, "fake")
    return claimed, lambda: worker._commit_page(
        claimed, [{"external_id": external_id, "title": "Film"}], 1, {"page": 2, "done": True}, 1)


def test_fenced_page_and_duplicate_race(postgres_service):
    jobs = postgres_service
    stale, commit = page(jobs, "10")
    live = jobs.heartbeat(stale)
    with pytest.raises(JobConflict):
        commit()
    with jobs.sessions() as db:
        assert global_snapshot(db).catalog_generation == 1
        assert db.scalar(sa.select(Entertainment.id)) is None
    assert jobs.get(live.id).cursor == {}
    jobs.complete(live)
    results = parallel([page(jobs, "10")[1] for _ in range(2)])
    assert sorted(r.items_imported for r in results) == [0, 1]
    assert sum(r.items_skipped for r in results) == 1
    with jobs.sessions() as db:
        state = global_snapshot(db)
        assert state.catalog_generation == state.content_generation == 2
    assert page(jobs, "10")[1]().items_imported == 0
    with jobs.sessions() as db:
        assert global_snapshot(db) == state


def test_concurrent_independent_writers(postgres_service):
    jobs = postgres_service
    with jobs.sessions.begin() as db:
        db.execute(sa.text("INSERT INTO users VALUES(1,'u','u','x')"))
        db.execute(sa.text("INSERT INTO entertainment(title,media_type) SELECT 'Film','MOVIE' "
                           "FROM generate_series(1,4)"))

    def rate(i):
        def write():
            with jobs.sessions.begin() as db:
                db.execute(sa.text("INSERT INTO ratings(user_id,entertainment_id,rating,created_at,updated_at) "
                                   "VALUES(1,:i,8,now(),now())"), {"i": i})
        return write

    actions = [rate(i) for i in range(1, 5)] + [page(jobs, str(i))[1] for i in range(2)]
    parallel(actions)
    with jobs.sessions() as db:
        snapshot = combined_snapshot(db, 1)
        assert snapshot.generations.ratings_generation == snapshot.user.preference_generation == 5
        assert snapshot.generations.catalog_generation == snapshot.generations.content_generation == 4


def test_bounded_mixed_workers(postgres_service):
    """Two independently claimed jobs and one rating writer, without retries."""
    jobs = postgres_service
    rounds = 50
    with jobs.sessions.begin() as db:
        db.execute(sa.text("INSERT INTO users VALUES(1,'u','u','x')"))
        title = db.scalar(sa.text("INSERT INTO entertainment(title,media_type) "
                                  "VALUES('Rated','MOVIE') RETURNING id"))
    with jobs.sessions() as db:
        before = combined_snapshot(db, 1)

    def ingest(index):
        owner = IngestionJobService(jobs.sessions)
        owner.create("TMDB", MediaType.MOVIE, "discover")
        job = owner.claim_next()
        worker = IngestionWorker(owner, None, "fake")

        def run():
            current = job
            for i in range(rounds):
                item = {"external_id": str(index*1000+i), "title": "Film"}
                current = worker._commit_page(current, [item], 1, {"page": i+2}, rounds)
                assert current.items_imported == i+1
                with jobs.sessions() as db:
                    assert db.scalar(sa.text(
                        "SELECT lease_expires_at > clock_timestamp() FROM ingestion_jobs "
                        "WHERE id=:id AND version=:version AND worker_id=:owner AND status='running'"
                    ), dict(id=current.id, version=current.version, owner=owner.worker_id))
            owner.complete(current)
        return run

    def rate():
        for i in range(rounds):
            with jobs.sessions.begin() as db:
                if i == 0:
                    db.execute(sa.text("INSERT INTO ratings(user_id,entertainment_id,rating,created_at,updated_at) "
                                       "VALUES(1,:title,8,now(),now())"), dict(title=title))
                else:
                    assert db.execute(sa.text("UPDATE ratings SET rating=:score WHERE user_id=1"),
                                      dict(score=8+i%2)).rowcount == 1

    parallel([ingest(1), ingest(2), rate])
    with jobs.sessions() as db:
        after = combined_snapshot(db, 1)
        assert after.generations.epoch == before.generations.epoch
        assert after.user.account_revision == before.user.account_revision
        assert after.user.preference_generation == before.user.preference_generation + rounds
        assert after.generations.ratings_generation == before.generations.ratings_generation + rounds
        assert after.generations.catalog_generation == before.generations.catalog_generation + 2*rounds
        assert after.generations.content_generation == before.generations.content_generation + 2*rounds
        assert db.scalar(sa.text("SELECT count(*) FROM recommendation_pending")) == 0
        assert db.scalar(sa.text("SELECT count(*) FROM entertainment")) == 1 + 2*rounds
