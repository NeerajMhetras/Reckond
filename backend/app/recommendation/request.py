"""One authenticated database snapshot and one captured model state per request."""
from dataclasses import dataclass
import logging

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import Principal, unauthorized
from app.recommendation.cache import ITEMS, ROUTE_LIMIT, encode, lookup, policy, store
from app.recommendation.generations import MissingAccount, request_snapshot
from app.recommendation.lifecycle import Published, read_snapshot
from app.recommendation.recommender import recommend_for_user

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CacheInfo:
    outcome: str
    mode: str
    content: str
    collaborative: str
    reason: str | None
    lookup: str


def recommendations(db: Session, principal: Principal, state: Published, client, *, on_delivery=None):
    encoded = None
    reason = None
    with read_snapshot(db):
        try:
            snapshot, rated = request_snapshot(db, principal.user_id)
        except MissingAccount:
            raise unauthorized() from None
        if snapshot.user.account_revision != principal.account_revision:
            raise unauthorized()
        decision = policy(snapshot, rated, state)
        mode = decision.mode
        key = decision.identity.key() if decision.identity else None
        # One bounded GET while the transaction is pinned. No re-keying on a miss.
        rows, outcome = lookup(client, key, ROUTE_LIMIT) if key else (None, "bypass")
        read = outcome
        if rows is None:
            observations = []
            result = recommend_for_user(db, principal.user_id, ROUTE_LIMIT, state=state,
                                        observe=observations.append)
            info, = observations
            rows = ITEMS.validate_python(result, strict=True, extra="forbid")
            if info.fallback not in (None, "cold_start"):
                reason = mode = info.fallback
                outcome = "bypass"
            elif key and read != "read_failure":
                encoded = encode(key, rows)

        if on_delivery is not None:
            on_delivery(snapshot.generations.epoch, rows)

    # Return the connection before any write, including a slow or failed SETEX.
    if encoded is not None and not store(client, key, encoded, settings.RECOMMENDATION_CACHE_TTL):
        outcome = "write_failure"
    diagnostics = CacheInfo(outcome, mode, decision.content, decision.collaborative, reason, read)
    logger.debug("recommendation_cache", extra=vars(diagnostics))
    return rows, diagnostics
