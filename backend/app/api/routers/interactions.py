"""Private, authenticated interaction commands. Each batch commits or fails as a unit."""
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.security import Principal, get_principal
from app.database.dependencies import get_db
from app.schemas.interactions.behaviour import Batch, ConsentChange, FeedbackChange
from app.services import interaction_service as service


class PrivateRoute(APIRoute):
    async def handle(self, scope, receive, send):
        remaining = 32768

        async def bounded():
            nonlocal remaining
            message = await receive()
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(413, "Request too large")
            return message

        await super().handle(scope, bounded, send)

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                # Suppress raw payloads and attribution proofs in error responses.
                raise HTTPException(422, "Invalid interaction request") from None

        return private


router = APIRouter(prefix="/interactions", tags=["Interactions"], route_class=PrivateRoute)
Database = Annotated[Session, Depends(get_db)]
Actor = Annotated[Principal, Depends(get_principal)]
MediaID = Annotated[int, Path(ge=1, le=2147483647)]


@contextmanager
def command(db, actor, response, *, write=True):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        with db.begin():
            yield service.authenticate(db, actor, write=write)
    except IntegrityError:
        raise HTTPException(409, "Interaction conflicts with current state") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Interaction storage unavailable") from None


@router.get("/consent")
def preferences(db: Database, actor: Actor, response: Response):
    with command(db, actor, response, write=False) as uid:
        return service.consent(db, uid)


@router.put("/consent")
def set_preferences(change: ConsentChange, db: Database, actor: Actor, response: Response):
    with command(db, actor, response) as uid:
        return service.consent(db, uid, change)


@router.delete("/events")
def erase_history(db: Database, actor: Actor, response: Response):
    with command(db, actor, response) as uid:
        return service.consent(db, uid, erase=True)


@router.post("/events")
def observations(batch: Batch, db: Database, actor: Actor, response: Response):
    with command(db, actor, response):
        return service.observe(db, actor, batch)


@router.get("/events")
def history(db: Database, actor: Actor, response: Response, limit: int = Query(20, ge=1, le=100)):
    with command(db, actor, response, write=False) as uid:
        return service.recent(db, uid, limit)


@router.get("/feedback/{media_id}")
def get_feedback(media_id: MediaID, db: Database, actor: Actor, response: Response):
    with command(db, actor, response, write=False) as uid:
        return service.feedback(db, uid, media_id)


@router.put("/feedback/{media_id}")
def set_feedback(media_id: MediaID, change: FeedbackChange, db: Database, actor: Actor, response: Response):
    with command(db, actor, response) as uid:
        return service.feedback(db, uid, media_id, change)
