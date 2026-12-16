from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    SECRET_KEY: str
    TMDB_API_KEY: str
    DATABASE_URL: str
    GOOGLE_BOOKS_API_KEY: str
    IGDB_CLIENT_ID: str
    IGDB_CLIENT_SECRET_KEY: str
    FRONTEND_URL: str
    VALKEY_URL: str = "redis://localhost:6379/0"
    REDIS_URL: str | None = None
    RECOMMENDATION_CACHE_TTL: int = 300

    INGESTION_MAX_PENDING: int = Field(default=100, ge=0)
    INGESTION_MAX_ACTIVE: int = Field(default=100, ge=0)
    INGESTION_BACKFILL_BATCH: int = Field(default=20, ge=1)

    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env"
    )


settings = Settings()