"""Recommendation v2 wire format and cache eligibility. No database writes."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from uuid import UUID

import redis
from pydantic import BaseModel, FiniteFloat, TypeAdapter, model_validator

from app.models.media.entertainment import MediaType
from app.models.media.series.series import AnimationType, SeriesType
from app.recommendation.generations import CombinedSnapshot
from app.recommendation.lifecycle import Published
from app.schemas.media.entertainment import MediaResponse
from app.schemas.recommendation.recommendation import RecommendationResponse

ROUTE_LIMIT = 10
CACHE_HEADER = "X-Recommendation-Cache"
OUTCOMES = {"hit", "miss", "bypass", "read_failure", "write_failure", "invalid"}


@dataclass(frozen=True)
class CacheIdentity:
    epoch: UUID
    user_id: int
    account_revision: UUID
    preference: int
    catalog: int
    content: int | None
    ratings: int
    content_model: int | None
    collaborative_model: int | None
    limit: int
    mode: str
    schema: int = 2
    algorithm: int = 1

    def key(self) -> str:
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), default=str)
        return f"recommendations:v{self.schema}:" + sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class Policy:
    identity: CacheIdentity | None
    mode: str
    content: str
    collaborative: str


def policy(snapshot: CombinedSnapshot, rated: bool, state: Published, limit=ROUTE_LIMIT) -> Policy:
    g, u = snapshot.generations, snapshot.user
    content = state.freshness("content", g)
    collaborative = state.freshness("collaborative", g)
    if rated and (content != "current" or collaborative != "current"):
        return Policy(None, "degraded", content, collaborative)
    mode = "hybrid" if rated else "cold_start"
    identity = CacheIdentity(
        epoch=g.epoch, user_id=u.user_id, account_revision=u.account_revision,
        preference=u.preference_generation, catalog=g.catalog_generation,
        content=g.content_generation if rated else None, ratings=g.ratings_generation,
        content_model=state.content.version.generation if rated else None,
        collaborative_model=state.collaborative.version.generation if rated else None,
        mode=mode, limit=limit,
    )
    return Policy(identity, mode, content, collaborative)


# MediaResponse.details is deliberately flexible for the public API. The cache
# accepts only the complete projections emitted by build_media_response.
class _Named(BaseModel):
    id: int
    name: str


class _Cast(BaseModel):
    person: _Named
    character: str | None
    cast_order: int | None


class _Crew(BaseModel):
    person: _Named
    department: str | None
    job: str | None


class _Screen(BaseModel):
    genres: list[_Named]
    keywords: list[_Named]
    cast: list[_Cast]
    crew: list[_Crew]


class _Movie(_Screen):
    runtime: int | None
    budget: int | None
    revenue: int | None


class _Series(_Screen):
    series_type: SeriesType
    animation_type: AnimationType | None
    number_of_seasons: int | None
    number_of_episodes: int | None


class _Book(BaseModel):
    isbn: str | None
    pages: int | None
    publisher: str | None
    authors: list[str]


class _Game(BaseModel):
    platforms: list[str]


class _Media(MediaResponse):
    details: _Movie | _Series | _Book | _Game | None

    @model_validator(mode="after")
    def validate_branch(self):
        branch = {MediaType.MOVIE: _Movie, MediaType.SERIES: _Series,
                  MediaType.BOOK: _Book, MediaType.GAME: _Game}
        if "details" not in self.model_fields_set or (
                self.details is not None and not isinstance(self.details, branch[self.media_type])):
            raise ValueError("Invalid media projection")
        return self


class _Item(RecommendationResponse):
    media: _Media
    score: FiniteFloat


ITEMS = TypeAdapter(list[_Item])


def encode(key: str, rows: list) -> str:
    # Bind the serialized response to this exact key and detect accidental corruption.
    body = ITEMS.dump_json(rows).decode()
    return sha256((key + body).encode()).hexdigest() + ":" + body


def decode(key: str, raw: str, limit=ROUTE_LIMIT):
    if not isinstance(raw, str):
        raise ValueError("Invalid cache wire type")
    digest, _, body = raw.partition(":")
    if not body or digest != sha256((key + body).encode()).hexdigest():
        raise ValueError("Invalid cache checksum")
    items = ITEMS.validate_json(body, strict=True, extra="forbid")
    if len(items) > limit or len({row.media.id for row in items}) != len(items):
        raise ValueError("Invalid cached recommendation list")
    return items


def lookup(client, key, limit):
    try:
        raw = client.get(key)
    except (redis.RedisError, OSError):
        return None, "read_failure"
    except UnicodeError:
        return None, "invalid"
    if raw is None:
        return None, "miss"
    try:
        return decode(key, raw, limit), "hit"
    except (ValueError, TypeError, RecursionError):
        return None, "invalid"


def store(client, key, encoded, ttl):
    try:
        return bool(client.setex(key, ttl, encoded))
    except (redis.RedisError, OSError, ValueError):
        return False
