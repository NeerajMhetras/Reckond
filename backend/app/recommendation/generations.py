"""Read-only generation inspection. Each snapshot uses one database statement.

A writer can see its own data before deferred global counters advance. Use a
fresh read transaction after commit for a snapshot of published changes.
"""
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.recommendation_generation import (
    RecommendationGeneration as Global,
    RecommendationTrackingEpoch as Epoch,
    RecommendationUserGeneration as Preference,
)
from app.models.user.user import User


class InvalidGenerationState(RuntimeError):
    """Tracking is incomplete or corrupt. Never interpret missing state as zero."""


class MissingAccount(InvalidGenerationState):
    """No account is visible in this snapshot."""


@dataclass(frozen=True)
class GlobalSnapshot:
    epoch: UUID
    catalog_generation: int
    content_generation: int
    ratings_generation: int


@dataclass(frozen=True)
class UserSnapshot:
    user_id: int
    preference_generation: int
    account_revision: UUID


@dataclass(frozen=True)
class CombinedSnapshot:
    generations: GlobalSnapshot
    user: UserSnapshot


def _counter(value, name):
    if type(value) is not int or value < 0:
        raise InvalidGenerationState(f"Missing or invalid {name} generation")
    return value


def _revision(value, name):
    if not isinstance(value, UUID) or not value.int:
        raise InvalidGenerationState(f"Missing or invalid {name}")
    return value


def _epoch():
    return select(Epoch.epoch).where(Epoch.singleton.is_(True)).scalar_subquery()


def tracking_epoch(db: Session) -> UUID:
    return _revision(db.scalar(select(_epoch()).execution_options(autoflush=False)), "tracking epoch")


def _globals():
    return [_epoch(), *(select(Global.generation).where(Global.name == name).scalar_subquery()
                        for name in ("catalog", "content", "ratings"))]


def _global_snapshot(epoch, catalog, content, ratings):
    return GlobalSnapshot(_revision(epoch, "tracking epoch"), _counter(catalog, "catalog"),
                          _counter(content, "content"), _counter(ratings, "ratings"))


def global_snapshot(db: Session) -> GlobalSnapshot:
    stmt = select(*_globals()).execution_options(autoflush=False)
    return _global_snapshot(*db.execute(stmt).one())


def _user_row(db, user_id, *columns):
    stmt = (select(User.id, Preference.preference_generation, Preference.account_revision, *columns)
            .outerjoin(Preference, Preference.user_id == User.id).where(User.id == user_id))
    row = db.execute(stmt.execution_options(autoflush=False)).one_or_none()
    if row is None:
        raise MissingAccount("Account does not exist")
    user = UserSnapshot(row[0], _counter(row[1], "preference"), _revision(row[2], "account revision"))
    return user, row[3:]


def user_snapshot(db: Session, user_id: int) -> UserSnapshot:
    return _user_row(db, user_id)[0]


def combined_snapshot(db: Session, user_id: int) -> CombinedSnapshot:
    user, values = _user_row(db, user_id, *_globals())
    return CombinedSnapshot(_global_snapshot(*values), user)


def ratings_snapshot(db: Session, user_id: int):
    """Read request ratings and their generation in one statement, even for cold users."""
    from app.models.interactions.rating import Rating

    counters = select(*_globals()).subquery()
    statement = (select(*counters.c, Rating.entertainment_id, Rating.rating)
                 .select_from(counters).outerjoin(Rating, Rating.user_id == user_id)
                 .execution_options(autoflush=False))
    rows = db.execute(statement).all()
    return _global_snapshot(*rows[0][:4]), rows if rows[0].entertainment_id is not None else []


def request_snapshot(db: Session, user_id: int) -> tuple[CombinedSnapshot, bool]:
    """Account, counters and cold-start eligibility in one statement, without loading ratings."""
    from app.models.interactions.rating import Rating

    rated = select(Rating.id).where(Rating.user_id == user_id).exists()
    user, values = _user_row(db, user_id, *_globals(), rated)
    return CombinedSnapshot(_global_snapshot(*values[:4]), user), values[4]
