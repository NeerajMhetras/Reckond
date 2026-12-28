import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.health import Probes, router as health_router
from app.recommendation.diagnostics import export, private_path
from app.api.routers.interactions import router as interaction_router
from app.api.routers.auth import router as auth_router
from app.api.routers.user import router as user_router
from app.api.routers.entertainment_log import router as entertainment_log_router
from app.api.routers.media import router as entertainment_router
from app.api.routers.watchlist import router as watchlist_router
from app.api.routers.rating import router as rating_router
from app.api.routers.review import router as review_router
from app.api.routers.recommendation import router as recommendation_router

from app.models.user.user import User
from app.models.user.password_reset_token import PasswordResetToken
from app.models.media.entertainment import Entertainment
from app.models.media.movie.movie import MovieDetails
from app.models.media.series.series import SeriesDetails
from app.models.media.game.game import GameDetails,Platform
from app.models.media.book.book import BookDetails, Author
from app.models.interactions.entertainment_log import EntertainmentLog
from app.models.interactions.watchlist import Watchlist
from app.models.interactions.rating import Rating
from app.models.interactions.review import Review
from app.core.redis import check_redis, close_redis
from app.core.config import settings
from app.database.database import engine
from app.recommendation.lifecycle import ModelManager
from app.recommendation.refresh import RefreshCoordinator


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    directory = settings.RECOMMENDATION_STATUS_DIR
    if directory is not None:
        private_path(directory, os.getpid())
    logger.info("application_starting")
    models = ModelManager(engine)
    _app.state.recommendation_models = models
    probes = _app.state.probes = Probes(models, engine, check_redis)
    refresh = RefreshCoordinator(models, settings.RECOMMENDATION_REFRESH)
    _app.state.recommendation_refresh = refresh
    stop = asyncio.Event()
    writer = None
    try:
        await probes.check("redis")
        refresh.start()
        if directory is not None:
            writer = asyncio.create_task(export(refresh, directory, stop))
        logger.info("application_started")
        yield
    finally:
        logger.info("application_stopping")
        stop.set()
        try:
            await refresh.shutdown()
        finally:
            try:
                if writer:
                    await writer
            finally:
                await asyncio.to_thread(close_redis)
                logger.info("application_stopped")


app = FastAPI(
    title = "Unified Entertainment Platform API",
    version = "1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        settings.FRONTEND_URL.rstrip("/"),
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Recommendation-Proof"],
)


app.include_router(health_router)
app.include_router(interaction_router)
app.include_router(user_router)
app.include_router(entertainment_log_router)
app.include_router(entertainment_router)
app.include_router(auth_router)
app.include_router(watchlist_router)
app.include_router(rating_router)
app.include_router(review_router)
app.include_router(recommendation_router)




@app.get("/")
async def root():
   return {"message": "Backend running"}

