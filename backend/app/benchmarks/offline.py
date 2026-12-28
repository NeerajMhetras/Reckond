"""Small synthetic, chronological Phase 6 regression comparator. No configured DB/Redis I/O."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import log2
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import (Entertainment, EntertainmentLog, Rating, RecommendationGeneration,
                        RecommendationTrackingEpoch, User)
from app.models.interactions.entertainment_log import LogAction
from app.models.media.entertainment import MediaType
from app.recommendation.lifecycle import ModelManager, input_session
from app.recommendation.popularity import get_popular_media
from app.recommendation.recommender import recommend_for_user

BASELINE = "cd68b60"
ORIGIN = datetime(2025, 1, 1, tzinfo=timezone.utc)
# Integer days represent availability/commit boundaries, not client action times.
CATALOG = (
    (0, 1, "Orbit", "movie", "space travel"),
    (0, 2, "Forest", "series", "nature"),
    (1, 3, "Orbit Atlas", "book", "space travel"),
    (1, 4, "Deep Orbit", "game", None),
    (1, 5, "Forest Walk", "movie", "nature"),
    (2, 6, "Unknown", "book", None),
    (2, 7, "Orbit Forest", "series", None),
    (12, 8, "Future", "game", "unseenfutureword"),
)
# User 1 has no rating at the first cutoff, 2 is sparse, 3 has conflicting signals.
# Users 4..6 supply three common raters. Later rows include an edit and a deletion.
RATINGS = (
    (2, 2, 1, 9), (3, 3, 1, 10), (4, 3, 2, 1), (5, 3, 5, 2), (6, 3, 6, 5),
    *((day, uid, mid, score) for uid in (4, 5, 6)
      for day, mid, score in ((3, 1, 9), (4, 3, 10), (5, 2, 2), (6, 4, 7))),
    (10, 1, 3, 8), (11, 2, 3, 9), (12, 3, 4, 8), (13, 3, 2, 9),
    (14, 2, 1, None), (20, 1, 4, 9), (21, 2, 7, 7), (22, 3, 8, 8),
)
LOGS = ((7, 2, 5), (17, 1, 2))
SPLITS = {"validation": (10, 20), "test": (20, 30)}


def metrics_at_k(ranked, relevant, k):
    if type(k) is not int or k < 1:
        raise ValueError("K must be positive")
    top = list(ranked)[:k]
    if len(top) != len(set(top)):
        raise ValueError("Duplicate results")
    truth = set(relevant)
    hits = [i for i, mid in enumerate(top, 1) if mid in truth]
    dcg = sum(1 / log2(i + 1) for i in hits)
    ideal = sum(1 / log2(i + 1) for i in range(1, min(k, len(truth)) + 1))
    return dict(precision=len(hits) / k, recall=len(hits) / len(truth) if truth else None,
                ndcg=dcg / ideal if ideal else None)


@dataclass(frozen=True)
class Prefix:
    catalog: tuple
    ratings: tuple
    logs: tuple


def split(name, uid, *, ratings=RATINGS):
    start, end = SPLITS[name]
    catalog = tuple(row for row in CATALOG if row[0] < start)
    logs = tuple(row for row in LOGS if row[0] < start)
    current, labels = {}, {}
    for day, user, mid, score in sorted(ratings, key=lambda row: row[0]):
        if day < start:
            if score is None:
                current.pop((user, mid), None)
            else:
                current[user, mid] = (day, user, mid, score)
        elif day < end and user == uid:
            labels[mid] = score
    excluded = {mid for _, user, mid in logs if user == uid}
    eligible = {row[1] for row in catalog if (uid, row[1]) not in current} - excluded
    relevant = {mid for mid in eligible if (labels.get(mid) or 0) >= 7}
    return Prefix(catalog, tuple(current.values()), logs), relevant


@contextmanager
def fixture_engine(prefix):
    engine = sa.create_engine("sqlite://")
    try:
        metadata = Entertainment.metadata
        metadata.create_all(engine, tables=[t for t in metadata.tables.values()
                                           if not t.name.startswith(("ingestion_", "backfill_"))])
        with Session(engine) as db, db.begin():
            db.add(RecommendationTrackingEpoch(epoch=UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")))
            db.add_all(RecommendationGeneration(name=s, generation=1)
                       for s in ("catalog", "content", "ratings"))
            db.add_all(User(id=i, username=f"fixture{i}", email=f"{i}@example.invalid",
                            password_hash="!") for i in range(1, 7))
            db.add_all(Entertainment(id=mid, title=title, media_type=MediaType(kind), description=desc)
                       for _, mid, title, kind, desc in prefix.catalog)
            for day, uid, mid, score in prefix.ratings:
                at = ORIGIN + timedelta(days=day)
                db.add(Rating(user_id=uid, entertainment_id=mid, rating=score, created_at=at, updated_at=at))
            for day, uid, mid in prefix.logs:
                at = ORIGIN.replace(tzinfo=None) + timedelta(days=day)
                db.add(EntertainmentLog(user_id=uid, entertainment_id=mid, action=LogAction.WATCHED,
                                        logged_at=at, created_at=at, updated_at=at))
        yield engine
    finally:
        engine.dispose()


def compare_baselines(name, uid, k=3):
    prefix, truth = split(name, uid)
    with fixture_engine(prefix) as engine:
        manager = ModelManager(engine)
        try:
            manager.initialize()
            state = manager.capture()
            if not state.content or not state.collaborative:
                raise RuntimeError("Fixture model could not be built")
            with input_session(engine) as db:
                rows = dict(phase6=recommend_for_user(db, uid, k, state=state),
                            popularity=get_popular_media(db, uid, k))
                result = {}
                for method, items in rows.items():
                    ids = [item["media"]["id"] for item in items]
                    result[method] = dict(ids=ids, scores=[item["score"] for item in items],
                                          metrics=metrics_at_k(ids, truth, k))
                return result
        finally:
            manager.shutdown()
