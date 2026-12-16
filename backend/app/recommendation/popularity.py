from itertools import islice

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.recommendation.result_loader import load_recommendation_media
from app.models.interactions.rating import Rating
from app.models.interactions.entertainment_log import EntertainmentLog

from app.utils.media_serializer import build_media_response


def get_popular_media(
    db: Session,
    user_id: int,
    limit: int = 10
):
    # --------------------------------
    # Media already seen by the user
    # --------------------------------

    seen_ids = {
        entertainment_id
        for (entertainment_id,) in (
            db.query(EntertainmentLog.entertainment_id)
            .filter(
                EntertainmentLog.user_id == user_id
            )
            .all()
        )
    }

    # Also exclude anything the user has rated
    rated_ids = {
        entertainment_id
        for (entertainment_id,) in (
            db.query(Rating.entertainment_id)
            .filter(
                Rating.user_id == user_id
            )
            .all()
        )
    }

    seen_ids.update(rated_ids)

    # --------------------------------
    # Calculate popularity
    # --------------------------------

    popular = (
        db.query(
            Rating.entertainment_id,
            func.avg(Rating.rating).label("avg_rating"),
            func.count(Rating.id).label("rating_count")
        )
        .group_by(
            Rating.entertainment_id
        )
        .order_by(
            func.count(Rating.id).desc(),
            func.avg(Rating.rating).desc()
        )
        .all()
    )

    unseen = (row for row in popular if row.entertainment_id not in seen_ids)
    recommendations = []
    # The original loop checked the limit after appending its first result.
    target = max(1, limit)
    while len(recommendations) < target:
        # Refill only if a title has disappeared since the aggregate query.
        batch = list(islice(unseen, target - len(recommendations)))
        if not batch:
            break
        media = load_recommendation_media(db, [row.entertainment_id for row in batch])
        recommendations.extend(
            {
                "media": build_media_response(media[row.entertainment_id]),
                "score": float(row.avg_rating),
            }
            for row in batch if row.entertainment_id in media
        )

    return recommendations
