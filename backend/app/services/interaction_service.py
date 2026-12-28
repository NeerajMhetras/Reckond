"""Private command handlers. Caller owns the transaction and the per-account lock."""
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from fastapi import HTTPException
from jose import JWTError, jwt
import sqlalchemy as sa

from app.core.security import ALGORITHM, SECRET_KEY, unauthorized
from app.models import Entertainment, InteractionEvent as Event, ItemFeedback, TrackingConsent, User
from app.models.recommendation_generation import RecommendationUserGeneration as Account
from app.recommendation.generations import tracking_epoch


def authenticate(db, principal, *, write):
    # Serialize commands, including the first consent insert. Deletion cannot
    # replace this user between the revision check and a child write.
    query = sa.select(User.id).join(Account).where(
        User.id == principal.user_id, Account.account_revision == principal.account_revision)
    # KEY SHARE also protects reads across statements under READ COMMITTED.
    query = query.with_for_update(of=User, read=not write, key_share=True)
    if db.scalar(query) is None:
        raise unauthorized()
    return principal.user_id


def now(db):
    if db.get_bind().dialect.name == "postgresql":
        return db.scalar(sa.select(sa.func.clock_timestamp()))
    return datetime.now(timezone.utc)


def conflict():
    raise HTTPException(409, "Conflicting action or stale version")


def consent(db, uid, change=None, *, erase=False):
    row = db.get(TrackingConsent, uid, with_for_update=bool(change or erase))
    enabled = bool(row and row.enabled)
    if change and change.enabled != enabled:
        if change.expected_version != (row.version if row else None):
            conflict()
        if row is None:
            row = TrackingConsent(user_id=uid)
            db.add(row)
        row.enabled = change.enabled
    elif erase:
        db.execute(sa.delete(Event).where(Event.user_id == uid))
    if row and (erase or row.enabled != enabled):
        row.version = uuid4()
        row.changed_at = now(db)
        db.flush()
        db.refresh(row)
    return dict(enabled=bool(row and row.enabled), version=row.version if row else None,
                epoch=tracking_epoch(db))


def feedback(db, uid, mid, change=None):
    query = sa.select(Entertainment.id).where(Entertainment.id == mid)
    if change:
        query = query.with_for_update(read=True, key_share=True)
    if db.scalar(query) is None:
        raise HTTPException(404, "Unknown entertainment item")
    row = db.get(ItemFeedback, (uid, mid), with_for_update=bool(change))
    at = now(db)
    state = row.state if row else "none"
    expires = row.expires_at if row else None
    if expires and expires.tzinfo is None:  # SQLite test projections lose the UTC offset.
        expires = expires.replace(tzinfo=timezone.utc)
    if expires and expires <= at:
        state = "none"
    if change and change.state != state:
        if change.expected_version != (row.version if row else None):
            conflict()
        if state == "not_interested" and change.state == "dismiss":
            conflict()
        if not row:
            row = ItemFeedback(user_id=uid, entertainment_id=mid)
            db.add(row)
        state = row.state = change.state
        row.version, row.changed_at = uuid4(), at
        row.expires_at = at + timedelta(days=30) if state == "dismiss" else None
        db.flush()
        db.refresh(row)
    return dict(state=state, version=row.version if row else None,
                expires_at=row.expires_at if state == "dismiss" else None)


def delivery(db, principal, epoch, rows):
    """Mint a new proof per opt-in delivery, independently of cache outcome."""
    row = db.get(TrackingConsent, principal.user_id)
    if not rows or not row or not row.enabled:
        return None
    return jwt.encode(dict(principal.claims(), aud="recommendation-delivery", epoch=str(epoch),
                           consent=str(row.version), slate=str(uuid4()), ids=[r.media.id for r in rows],
                           exp=datetime.now(timezone.utc) + timedelta(minutes=15)),
                      SECRET_KEY, algorithm=ALGORITHM)


def verified_slate(principal, batch):
    if not batch.proof:
        return None, {}
    try:
        claims = jwt.decode(batch.proof, SECRET_KEY, algorithms=[ALGORITHM],
                            audience="recommendation-delivery",
                            options={"require_exp": True, "require_aud": True})
        expected = dict(principal.claims(), epoch=str(batch.epoch), consent=str(batch.consent_version))
        if any(claims[k] != v for k, v in expected.items()):
            raise ValueError()
        positions = {mid: pos for pos, mid in enumerate(claims["ids"], 1)}
        if any(e.entertainment_id not in positions for e in batch.events):
            raise ValueError()
        return UUID(claims["slate"]), positions
    except (JWTError, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(403, "Invalid recommendation attribution") from None


def observe(db, principal, batch):
    uid = principal.user_id
    consent_row = db.get(TrackingConsent, uid, with_for_update=True)
    if (not consent_row or not consent_row.enabled or consent_row.version != batch.consent_version
            or tracking_epoch(db) != batch.epoch):
        raise HTTPException(403, "Tracking unavailable")
    slate, positions = verified_slate(principal, batch)
    unique = {}
    for event in batch.events:
        payload = (event.entertainment_id, event.kind, slate)
        if unique.setdefault(event.event_id, payload) != payload:
            conflict()
    ids = {mid for mid, _, _ in unique.values()}
    found = db.scalars(sa.select(Entertainment.id).where(Entertainment.id.in_(ids))
                       .order_by(Entertainment.id).with_for_update(read=True, key_share=True))
    if set(found) != ids:
        raise HTTPException(404, "Unknown entertainment item")

    existing = db.scalars(sa.select(Event).where(Event.user_id == uid, Event.event_id.in_(unique)))
    for row in existing:
        if (unique.pop(row.event_id) != (row.entertainment_id, row.kind, row.slate_id)
                or row.consent_version != batch.consent_version or row.epoch != batch.epoch):
            conflict()
    if unique:
        at = now(db)
        # The consent lock also serializes quota checks across API workers.
        recent = sa.select(Event.received_at).where(
            Event.user_id == uid, Event.received_at >= at - timedelta(days=1)
        ).order_by(Event.received_at.desc()).limit(501).subquery()
        day, minute = db.execute(sa.select(sa.func.count(), sa.func.count().filter(
            recent.c.received_at >= at - timedelta(minutes=1))).select_from(recent)).one()
        if day + len(unique) > 500 or minute + len(unique) > 60:
            raise HTTPException(429, "Observation limit reached", headers={"Retry-After": "60"})
        db.execute(sa.insert(Event.__table__), [
            dict(user_id=uid, event_id=eid, kind=kind, entertainment_id=mid, slate_id=slate_id,
                 position=positions.get(mid), received_at=at, consent_version=batch.consent_version,
                 epoch=batch.epoch)
            for eid, (mid, kind, slate_id) in unique.items()
        ])
    return dict(created=len(unique), duplicates=len(batch.events) - len(unique))


def recent(db, uid, limit):
    query = sa.select(Event.event_id, Event.entertainment_id, Event.kind, Event.received_at).where(
        Event.user_id == uid, Event.received_at >= now(db) - timedelta(days=90)
    ).order_by(Event.received_at.desc(), Event.event_id.desc()).limit(limit)
    return [dict(row) for row in db.execute(query).mappings()]
