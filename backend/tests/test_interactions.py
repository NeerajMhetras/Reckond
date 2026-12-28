"""Authenticated routes with private SQLite data, plus real PostgreSQL serialization tests."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from jose import jwt
from app.core.security import SECRET_KEY, ALGORITHM
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.api.routers import interactions, recommendation
from app.core.security import Principal, create_access_token
from app.database.dependencies import get_db
from app.models import InteractionEvent, ItemFeedback, TrackingConsent, User
from app.models.recommendation_generation import RecommendationTrackingEpoch
from app.recommendation.generations import combined_snapshot, user_snapshot
from app.recommendation.lifecycle import ModelManager
from app.schemas.interactions.behaviour import Batch, ConsentChange, FeedbackChange
from app.scripts.cleanup_interactions import cleanup
from app.services import interaction_service as service
from model_fixtures import database, populate
from test_recommendation_cache import FakeRedis

CONSENT = "/interactions/consent"
EVENTS = "/interactions/events"
FEEDBACK = "/interactions/feedback/3"
PICKS = "/recommendations/for-you"


def principal(engine, uid=1):
    with Session(engine) as db:
        return Principal(uid, user_snapshot(db, uid).account_revision)


def headers(engine, uid=1):
    return {"Authorization": "Bearer " + create_access_token(principal(engine, uid).claims())}


@pytest.fixture
def client(database, monkeypatch):
    with Session(database) as db, db.begin():
        populate(db)
    app = FastAPI()
    app.include_router(interactions.router)
    app.include_router(recommendation.router)
    manager = app.state.recommendation_models = ModelManager(database)
    manager.initialize()
    monkeypatch.setattr(recommendation, "redis_client", FakeRedis())

    def sessions():
        with Session(database) as db:
            yield db

    app.dependency_overrides[get_db] = sessions
    with TestClient(app, headers=headers(database)) as http:
        yield http
    manager.shutdown()
    assert database.pool.checkedout() == 0


def change(client, enabled, **kwargs):
    current = client.get(CONSENT, **kwargs).raise_for_status().json()
    return client.put(CONSENT, json=dict(enabled=enabled, expected_version=current["version"]),
                      **kwargs).raise_for_status().json()


def event(mid=3, kind="detail_view"):
    return dict(event_id=str(uuid4()), entertainment_id=mid, kind=kind)


def body(consent, *events, **kwargs):
    return dict(consent_version=consent["version"], epoch=consent["epoch"], events=list(events), **kwargs)


def test_consent_privacy_replay_and_history(client, database):
    initial = client.get(CONSENT).json()
    assert not initial["enabled"] and initial["version"] is None
    assert client.post(EVENTS, json=body(dict(initial, version=str(uuid4())), event())).status_code == 403
    enabled = change(client, True)
    assert change(client, True) == enabled
    first = event()
    batch = body(enabled, first, first, event(2))
    assert client.post(EVENTS, json=batch).json() == {"created": 2, "duplicates": 1}
    assert client.post(EVENTS, json=batch).json() == {"created": 0, "duplicates": 3}
    assert len(client.get(EVENTS + "?limit=1").json()) == 1
    assert client.get(EVENTS, headers=headers(database, 2)).json() == []
    assert client.post(EVENTS, json=body(enabled, event(), dict(first, entertainment_id=1))).status_code == 409
    assert client.post(EVENTS, json=body(enabled, event(), event(999))).status_code == 404
    assert len(client.get(EVENTS).json()) == 2
    change(client, False)
    assert client.post(EVENTS, json=batch).status_code == 403
    assert len(client.get(EVENTS).json()) == 2
    fresh = change(client, True)
    assert client.post(EVENTS, json=batch).status_code == 403
    assert client.delete(EVENTS).json()["enabled"]
    assert client.post(EVENTS, json=body(fresh, event())).status_code == 403
    assert client.get(EVENTS).json() == []
    client.headers.clear()
    assert client.get(EVENTS).status_code == 401


def test_strict_atomic_request_limits(client):
    enabled = change(client, True)
    for invalid in [dict(kind="rating"), dict(weight=1), dict(user_id=2),
                    dict(received_at="tomorrow"), dict(entertainment_id=True)]:
        result = client.post(EVENTS, json=body(enabled, event(), dict(event(), **invalid)))
        assert result.status_code == 422
        assert "tomorrow" not in result.text
    for n in [0, 21]:
        assert client.post(EVENTS, json=body(enabled, *[event() for _ in range(n)])).status_code == 422
    assert client.post(EVENTS, json={"junk": "x" * 33000}).status_code == 413
    assert not client.get(EVENTS).json()
    for _ in range(3):
        assert client.post(EVENTS, json=body(enabled, *[event() for _ in range(20)])).status_code == 200
    assert client.post(EVENTS, json=body(enabled, event())).status_code == 429


def test_feedback_without_consent_and_no_ranking_change(client, database, monkeypatch):
    with Session(database) as db:
        before = combined_snapshot(db, 1)
    original = client.get(PICKS)
    assert any(item["media"]["id"] == 3 for item in original.json())

    def put(state, version):
        return client.put(FEEDBACK, json=dict(state=state, expected_version=version))

    dismissed = put("dismiss", None).raise_for_status().json()
    assert put("dismiss", None).json() == dismissed
    assert client.get(FEEDBACK, headers=headers(database, 2)).json()["state"] == "none"
    assert put("not_interested", None).status_code == 409
    assert put("not_interested", dismissed["version"]).json()["expires_at"] is None
    persistent = client.get(FEEDBACK).json()
    assert put("dismiss", persistent["version"]).status_code == 409
    client.delete(EVENTS)
    assert client.get(FEEDBACK).json() == persistent
    cached = client.get(PICKS)
    assert cached.headers["X-Recommendation-Cache"] == "hit" and cached.json() == original.json()
    recommendation.redis_client.data.clear()
    assert client.get(PICKS).json() == original.json()
    neutral = put("none", persistent["version"]).json()
    assert neutral["state"] == "none"
    assert put("dismiss", neutral["version"]).status_code == 200
    monkeypatch.setattr(service, "now", lambda _: datetime.now(timezone.utc) + timedelta(days=31))
    assert client.get(FEEDBACK).json()["state"] == "none"
    with Session(database) as db:
        assert before == combined_snapshot(db, 1)


def test_signed_deliveries_ownership_and_epoch(client, database):
    request = {"X-Request-Attribution": "1"}
    assert "X-Recommendation-Proof" not in client.get(PICKS, headers=request).headers
    enabled = change(client, True)
    response = client.get(PICKS, headers=request)
    proof = response.headers["X-Recommendation-Proof"]
    assert response.headers["X-Recommendation-Cache"] == "hit"
    assert client.get(PICKS, headers=request).headers["X-Recommendation-Proof"] != proof
    assert client.get(EVENTS).json() == []
    mid = response.json()[0]["media"]["id"]
    batch = body(enabled, event(mid, "impression"), event(mid, "recommendation_click"), proof=proof)
    assert client.post(EVENTS, json=batch).json()["created"] == 2
    assert client.post(EVENTS, json=batch).json()["created"] == 0
    assert client.post(EVENTS, json=body(enabled, event(mid, "impression"), proof=proof)).status_code == 409
    assert client.post(EVENTS, json=body(enabled, event(1, "impression"), proof=proof)).status_code == 403
    assert client.post(EVENTS, json=dict(batch, proof="fake")).status_code == 403
    claims = jwt.get_unverified_claims(proof)
    expired = jwt.encode(dict(claims, exp=1), SECRET_KEY, algorithm=ALGORITHM)
    assert client.post(EVENTS, json=dict(batch, proof=expired)).status_code == 403
    assert client.get(EVENTS, headers={"Authorization": "Bearer " + proof}).status_code == 401
    assert len(client.get(EVENTS).json()) == 2
    other = headers(database, 2)
    alt = change(client, True, headers=other)
    assert client.post(EVENTS, headers=other, json=body(alt, event(mid, "impression"), proof=proof)).status_code == 403
    with database.begin() as db:
        db.execute(sa.update(RecommendationTrackingEpoch).values(epoch=uuid4()))
    assert client.post(EVENTS, json=batch).status_code == 403


def test_cleanup_bounded_and_independent(client, database):
    enabled = change(client, True)
    assert client.post(EVENTS, json=body(enabled, event(), event(), event(), event(2))).is_success
    assert client.put(FEEDBACK, json=dict(state="dismiss", expected_version=None)).is_success
    with database.begin() as db:
        db.execute(sa.update(InteractionEvent).where(InteractionEvent.entertainment_id == 3)
                   .values(received_at=datetime.now(timezone.utc) - timedelta(days=91)))
    assert len(client.get(EVENTS).json()) == 1
    assert cleanup(database, 2, 1) == 2
    assert cleanup(database) == 1
    assert cleanup(database) == 0
    assert len(client.get(EVENTS).json()) == 1
    assert client.get(FEEDBACK).json()["state"] == "dismiss"
    with pytest.raises(ValueError):
        cleanup(database, 50000)


def test_postgres_serialization_rollback_and_reuse(postgres_service):
    engine = postgres_service.sessions.kw["bind"]
    with Session(engine) as db, db.begin():
        populate(db)
    actor = principal(engine)
    with Session(engine) as db, db.begin():
        initial = combined_snapshot(db, 1)
        enabled = service.consent(db, 1, ConsentChange(enabled=True, expected_version=None))
    payload = Batch(**body(enabled, event()))
    barrier = Barrier(2)

    def insert():
        barrier.wait(timeout=5)
        with Session(engine) as db, db.begin():
            service.authenticate(db, actor, write=True)
            return service.observe(db, actor, payload)["created"]

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: insert(), range(2))) == [0, 1]
    with Session(engine) as db:
        service.feedback(db, 1, 3, FeedbackChange(state="dismiss", expected_version=None))
        db.rollback()
        assert db.get(ItemFeedback, (1, 3)) is None
    def update(state):
        barrier.wait(timeout=5)
        with Session(engine) as db, db.begin():
            service.authenticate(db, actor, write=True)
            try:
                service.feedback(db, 1, 4, FeedbackChange(state=state, expected_version=None))
            except HTTPException as exc:
                return exc.status_code
            return 200

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(update, ["dismiss", "not_interested"])) == [200, 409]
    assert cleanup(engine) == 0
    started = Event()

    def late_insert():
        with Session(engine) as db, db.begin():
            started.set()
            service.authenticate(db, actor, write=True)
            return service.observe(db, actor, Batch(**body(enabled, event(4))))

    with ThreadPoolExecutor(1) as pool:
        with Session(engine) as db, db.begin():
            service.authenticate(db, actor, write=True)
            service.consent(db, 1, ConsentChange(enabled=False, expected_version=enabled["version"]))
            pending = pool.submit(late_insert)
            assert started.wait(5)
        with pytest.raises(HTTPException) as denied:
            pending.result(timeout=5)
        assert denied.value.status_code == 403
    with Session(engine) as db, db.begin():
        assert combined_snapshot(db, 1) == initial
        service.feedback(db, 1, 3, FeedbackChange(state="dismiss", expected_version=None))
        db.execute(sa.delete(User).where(User.id == 1))
        db.add(User(id=1, username="new", email="new@example.org", password_hash="x"))
    with Session(engine) as db:
        assert not service.recent(db, 1, 10)
        assert db.get(TrackingConsent, 1) is None and db.get(ItemFeedback, (1, 3)) is None
        with pytest.raises(HTTPException):
            service.authenticate(db, actor, write=True)
