from collections import defaultdict
import time
from sqlalchemy.orm import Session

from app.models.media.entertainment import Entertainment
from app.models.interactions.entertainment_log import EntertainmentLog
from app.models.interactions.rating import Rating

# from app.recommendation.content_based import get_similar_media

from app.recommendation.content_engine import get_content_model,get_content_scores

from app.recommendation.popularity import get_popular_media

from app.recommendation.collaborative_engine import get_collaborative_recommendations, get_collaborative_model

from app.utils.media_serializer import build_media_response


def get_rating_weight(rating: int) -> float:
    """
    Convert a 1-10 rating into a preference weight.

    10 -> +1.0
     9 -> +0.8
     8 -> +0.6
     7 -> +0.4
     6 -> +0.2
     5 ->  0.0
     4 -> -0.2
     3 -> -0.4
     2 -> -0.6
     1 -> -0.8
    """

    return (rating - 5) / 5


def recommend_for_user(
    db: Session,
    user_id: int,
    limit: int = 10,
    *, _mark=None,
):
    start = time.perf_counter()
    ratings = (
        db.query(Rating)
        .filter(
            Rating.user_id == user_id
        )
        .all()
    )
    print("ratings query:", time.perf_counter() - start)


    # --------------------------------
    # Get user's entertainment logs
    # --------------------------------

    logs = (
        db.query(EntertainmentLog)
        .filter(
            EntertainmentLog.user_id == user_id
        )
        .all()
    )

    print("ratings + logs:", time.perf_counter() - start)

    # --------------------------------
    # Items user has already seen
    # --------------------------------

    if _mark:
        _mark()
    seen_ids = {
        log.entertainment_id
        for log in logs
    }

    # Also exclude anything they've rated
    seen_ids.update(
        rating.entertainment_id
        for rating in ratings
    )

    # --------------------------------
    # No ratings → popularity fallback
    # --------------------------------

    if _mark:
        _mark("seen_filter")
    if not ratings:
        if _mark:
            _mark(fallback=True)
        return get_popular_media(
            db=db,
            user_id=user_id,
            limit=limit
        )

    # ================================================
    # CONTENT-BASED SCORES
    # ================================================

    if _mark:
        _mark()
    content_start = time.perf_counter()
    content_scores = defaultdict(float)

    content_model = get_content_model(db)

    content_score_array = get_content_scores(
        content_model,
        ratings
    )

    if _mark:
        _mark("content_candidates")
    if content_score_array is None:
        content_scores = {}
    else:
        content_scores = {
            media_id: float(content_score_array[index])
            for index, media_id in enumerate(content_model.media_ids)
            if media_id not in seen_ids
        }

    if _mark:
        _mark("content_selection")
    print(f"Content scoring time take: {time.perf_counter() - content_start}")

    # ================================================
    # COLLABORATIVE SCORES
    # ================================================

    collaborative_start = time.perf_counter()

    collaborative_model = get_collaborative_model(db)

    print(
        f"Collaborative model retrieval: "
        f"{time.perf_counter() - collaborative_start:.4f}s",
        flush=True,
    )

    if _mark:
        _mark()
    scoring_start = time.perf_counter()

    collaborative_results = get_collaborative_recommendations(
        model=collaborative_model,
        user_id=user_id,
        limit=50,
    )

    if _mark:
        _mark("collaborative_candidates")
    print(
        f"Collaborative scoring: "
        f"{time.perf_counter() - scoring_start:.4f}s",
        flush=True,
    )

    if _mark:
        _mark()
    collaborative_scores = {
        media_id: score
        for media_id, score in collaborative_results
        if media_id not in seen_ids
    }

    # ================================================
    # NORMALIZE CONTENT SCORES
    # ================================================

    if _mark:
        _mark("seen_filter")
    if content_scores:

        max_content = max(
            content_scores.values()
        )

        min_content = min(
            content_scores.values()
        )

        if max_content != min_content:

            content_scores = {
                media_id:
                (score - min_content)
                / (max_content - min_content)

                for media_id, score
                in content_scores.items()
            }

        else:

            content_scores = {
                media_id: 1.0
                for media_id in content_scores
            }

    # ================================================
    # NORMALIZE COLLABORATIVE SCORES
    # ================================================

    if collaborative_scores:

        max_collaborative = max(
            collaborative_scores.values()
        )

        min_collaborative = min(
            collaborative_scores.values()
        )

        if max_collaborative != min_collaborative:

            collaborative_scores = {
                media_id:
                (score - min_collaborative)
                / (max_collaborative - min_collaborative)

                for media_id, score
                in collaborative_scores.items()
            }

        else:

            collaborative_scores = {
                media_id: 1.0
                for media_id in collaborative_scores
            }

    # ================================================
    # COMBINE CANDIDATES
    # ================================================

    candidate_ids = (
        set(content_scores.keys())
        |
        set(collaborative_scores.keys())
    )

    if not candidate_ids:
        if _mark:
            _mark(fallback=True)
        return get_popular_media(
            db=db,
            user_id=user_id,
            limit=limit
        )

    # ================================================
    # HYBRID SCORE
    # ================================================

    recommendation_scores = {}

    for media_id in candidate_ids:

        content_score = content_scores.get(
            media_id,
            0.0
        )

        collaborative_score = collaborative_scores.get(
            media_id,
            0.0
        )

        hybrid_score = (
            0.7 * content_score
            +
            0.3 * collaborative_score
        )

        recommendation_scores[media_id] = (
            hybrid_score
        )

    # ================================================
    # RANK
    # ================================================

    if _mark:
        _mark("normalize_combine")
    ranked = sorted(
        recommendation_scores.items(),
        key=lambda x: x[1],
        reverse=True
    )

    # --------------------------------
    # Fetch media objects
    # --------------------------------

    media_ids = [
        media_id
        for media_id, _ in ranked[:limit]
    ]

    if _mark:
        _mark("ranking")
    media_list = (
        db.query(Entertainment)
        .filter(
            Entertainment.id.in_(media_ids)
        )
        .all()
    )

    media_map = {
        media.id: media
        for media in media_list
    }

    # --------------------------------
    # Build final response
    # --------------------------------

    if _mark:
        _mark("database_retrieval")
    response = [
        {
            "media": build_media_response(
                media_map[media_id]
            ),
            "score": score
        }
        for media_id, score in ranked[:limit]
        if media_id in media_map
    ]
    if _mark:
        _mark("media_serialization")
    return response
