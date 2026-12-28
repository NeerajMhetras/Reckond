import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from app.core.config import settings


cache_url = settings.REDIS_URL or settings.VALKEY_URL


def new_client():
    # Apply limits after URL parsing so URL query parameters cannot extend retries.
    pool = redis.ConnectionPool.from_url(cache_url)
    pool.connection_kwargs.update(decode_responses=True, socket_connect_timeout=settings.REDIS_CONNECT_TIMEOUT,
                                  socket_timeout=settings.REDIS_SOCKET_TIMEOUT, retry=Retry(NoBackoff(), 0),
                                  retry_on_error=[], retry_on_timeout=False)
    return redis.Redis.from_pool(pool)


redis_client = new_client()


def check_redis() -> bool:
    try:
        redis_client.ping()
        return True
    except (redis.RedisError, OSError):
        return False


def close_redis() -> None:
    redis_client.close()
