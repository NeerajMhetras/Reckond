import json
import logging

import redis

from app.core.redis import redis_client


logger = logging.getLogger(__name__)


class JsonCache:
    def get(self, key: str):
        try:
            value = redis_client.get(key)
            if value is None:
                return None
            return json.loads(value)
        except (redis.exceptions.RedisError, json.JSONDecodeError):
            logger.warning("Valkey cache read failed")
            return None

    def set(self, key: str, value, ttl: int) -> bool:
        try:
            redis_client.setex(key, ttl, json.dumps(value))
            return True
        except (redis.exceptions.RedisError, TypeError, ValueError):
            logger.warning("Valkey cache write failed")
            return False

    def delete(self, key: str) -> bool:
        try:
            redis_client.delete(key)
            return True
        except redis.exceptions.RedisError:
            logger.warning("Valkey cache invalidation failed")
            return False


cache = JsonCache()
