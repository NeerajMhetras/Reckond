from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from app.services.interaction_service import delivery
from app.core.redis import redis_client
from app.core.security import Principal, get_principal
from app.database.dependencies import get_db
from app.recommendation.cache import CACHE_HEADER
from app.recommendation.request import recommendations
from app.schemas.recommendation.recommendation import RecommendationResponse

router = APIRouter(prefix="/recommendations", tags=["Recommendations"])


@router.get("/for-you", response_model=list[RecommendationResponse])
def get_for_you(
    request: Request,
    response: Response,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    manager = request.app.state.recommendation_models
    manager.metrics.request()
    state = manager.capture()

    def issue(epoch, rows):
        proof = delivery(db, principal, epoch, rows)
        if proof:
            response.headers["X-Recommendation-Proof"] = proof
            response.headers["Cache-Control"] = "private, no-store"

    callback = issue if request.headers.get("X-Request-Attribution") == "1" else None
    rows, info = recommendations(db, principal, state, redis_client, on_delivery=callback)
    manager.metrics.response(info)
    response.headers[CACHE_HEADER] = info.outcome
    return rows
