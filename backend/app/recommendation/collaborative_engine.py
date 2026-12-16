
from dataclasses import dataclass
from math import sqrt

from collections import defaultdict

from sqlalchemy.orm import Session

from app.models.interactions.rating import Rating


MIN_COMMON_USERS = 3
MIN_RATING_FOR_RECOMMENDATION = 7


@dataclass
class CollaborativeModel:
    # user_id -> {entertainment_id: rating}
    user_ratings: dict[int, dict[int, int]]

    # entertainment_id -> {user_id: rating}
    item_vectors: dict[int, dict[int, int]]

    # user_id -> average rating
    user_averages: dict[int, float]

    # entertainment_id -> {user_id: centered rating}
    centered_vectors: dict[int, dict[int, float]]

    # entertainment_id -> centered vector norm
    vector_norms: dict[int, float]

    # user_id -> set of rated entertainment IDs
    user_item_index: dict[int, set[int]]


_collaborative_model: CollaborativeModel | None = None


def build_collaborative_model(db: Session, *, _mark=None) -> CollaborativeModel:

    ratings = db.query(Rating).all()
    if _mark:
        _mark("ratings_load")

    user_ratings = defaultdict(dict)
    item_vectors = defaultdict(dict)

    for rating in ratings:
        user_ratings[rating.user_id][rating.entertainment_id] = rating.rating
        item_vectors[rating.entertainment_id][rating.user_id] = rating.rating

    user_averages = {
        user_id: sum(values.values()) / len(values)
        for user_id, values in user_ratings.items()
        if values
    }

    centered_vectors = {}

    for item_id, vector in item_vectors.items():
        centered_vectors[item_id] = {
            user_id: rating - user_averages[user_id]
            for user_id, rating in vector.items()
        }

    vector_norms = {
        item_id: sqrt(sum(value * value for value in vector.values()))
        for item_id, vector in centered_vectors.items()
    }

    user_item_index = {
        user_id: set(items.keys())
        for user_id, items in user_ratings.items()
    }

    return CollaborativeModel(
        user_ratings=dict(user_ratings),
        item_vectors=dict(item_vectors),
        user_averages=user_averages,
        centered_vectors=centered_vectors,
        vector_norms=vector_norms,
        user_item_index=user_item_index,
    )


def get_collaborative_model(db: Session) -> CollaborativeModel:

    global _collaborative_model

    if _collaborative_model is None:
        import time

        print("Building collaborative model...", flush=True)
        start = time.perf_counter()

        model = build_collaborative_model(db)

        print(
            f"Collaborative model built in "
            f"{time.perf_counter() - start:.3f}s; "
            f"{len(model.user_ratings)} users, "
            f"{len(model.item_vectors)} items",
            flush=True,
        )

        _collaborative_model = model

    return _collaborative_model


def cosine_similarity(
    vector_a: dict[int, float],
    vector_b: dict[int, float],
    norm_a: float,
    norm_b: float,
) -> float:
    """Cosine similarity using only users who rated both items."""

    if len(vector_a) > len(vector_b):
        vector_a, vector_b = vector_b, vector_a

    common_users = 0
    dot_product = 0.0

    for user_id, rating_a in vector_a.items():
        rating_b = vector_b.get(user_id)

        if rating_b is not None:
            common_users += 1
            dot_product += rating_a * rating_b

    if common_users < MIN_COMMON_USERS:
        return 0.0

    if norm_a == 0 or norm_b == 0:
        return 0.0

    return dot_product / (norm_a * norm_b)


def get_collaborative_recommendations(
    model: CollaborativeModel,
    user_id: int,
    limit: int = 20,
    *, _mark=None,
) -> list[tuple[int, float]]:
    """Score items using a prebuilt model."""

    current_user_ratings = model.user_ratings.get(user_id)

    if not current_user_ratings:
        return []

    rated_items = set(current_user_ratings)
    recommendations = defaultdict(float)

    # Only start from items the user rated 7 or higher.
    for item_id, user_rating in current_user_ratings.items():
        if user_rating < MIN_RATING_FOR_RECOMMENDATION:
            continue

        target_vector = model.centered_vectors.get(item_id)

        if not target_vector:
            continue

        if _mark:
            _mark()
        target_users = target_vector.keys()
        candidate_common_users = defaultdict(int)

        # Find unrated items that share enough raters with this item.
        for other_user_id in target_users:
            for candidate_id in model.user_item_index.get(other_user_id, ()):
                if candidate_id not in rated_items:
                    candidate_common_users[candidate_id] += 1

        if _mark:
            _mark("candidate_retrieval")
        for candidate_id, common_count in candidate_common_users.items():
            if common_count < MIN_COMMON_USERS:
                continue

            candidate_vector = model.centered_vectors.get(candidate_id)

            if not candidate_vector:
                continue

            if _mark:
                _mark()
            similarity = cosine_similarity(
                target_vector,
                candidate_vector,
                model.vector_norms[item_id],
                model.vector_norms[candidate_id],
            )

            if _mark:
                _mark("similarity")
            if similarity > 0:
                recommendations[candidate_id] += similarity * user_rating

    return sorted(
        recommendations.items(),
        key=lambda item: item[1],
        reverse=True,
    )[:limit]
