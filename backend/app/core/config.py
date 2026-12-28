from pathlib import Path
from pydantic import BaseModel, Field, FiniteFloat, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent.parent


class RefreshSettings(BaseModel):
    poll_seconds: FiniteFloat = Field(default=5, gt=0)
    content_debounce: FiniteFloat = Field(default=10, ge=0)
    content_max_delay: FiniteFloat = Field(default=60, gt=0)
    collaborative_debounce: FiniteFloat = Field(default=2, ge=0)
    collaborative_max_delay: FiniteFloat = Field(default=5, gt=0)
    retry_initial: FiniteFloat = Field(default=5, gt=0)
    retry_max: FiniteFloat = Field(default=300, gt=0)

    @model_validator(mode="after")
    def check_retry(self):
        if (self.content_debounce > self.content_max_delay
                or self.collaborative_debounce > self.collaborative_max_delay):
            raise ValueError("debounce must not exceed maximum batching delay")
        if self.retry_initial > self.retry_max:
            raise ValueError("retry_initial must not exceed retry_max")
        return self


class Settings(BaseSettings):
    RECOMMENDATION_REFRESH: RefreshSettings = Field(default_factory=RefreshSettings)
    SECRET_KEY: str
    TMDB_API_KEY: str
    DATABASE_URL: str
    GOOGLE_BOOKS_API_KEY: str
    IGDB_CLIENT_ID: str
    IGDB_CLIENT_SECRET_KEY: str
    FRONTEND_URL: str
    VALKEY_URL: str = "redis://localhost:6379/0"
    REDIS_URL: str | None = None
    RECOMMENDATION_CACHE_TTL: int = Field(default=300, gt=0, le=2147483647)
    REDIS_CONNECT_TIMEOUT: FiniteFloat = Field(default=.2, gt=0, le=30)
    REDIS_SOCKET_TIMEOUT: FiniteFloat = Field(default=.2, gt=0, le=30)
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=1000)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0, le=1000)
    DB_POOL_TIMEOUT: FiniteFloat = Field(default=30, gt=0, le=600)
    RECOMMENDATION_STATUS_DIR: Path | None = None

    INGESTION_MAX_PENDING: int = Field(default=100, ge=0)
    INGESTION_MAX_ACTIVE: int = Field(default=100, ge=0)
    INGESTION_BACKFILL_BATCH: int = Field(default=20, ge=1)

    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env", env_nested_delimiter="__"
    )


settings = Settings()