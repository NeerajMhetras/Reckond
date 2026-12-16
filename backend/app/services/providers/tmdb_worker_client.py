"""Retry policy shared by discovery and detail GETs in one worker."""
import asyncio
import math
import random
import time
from email.utils import parsedate_to_datetime

import httpx


class TransientTMDBError(Exception):
    """Exhausted retries. Never include the API key or URL in the message."""


def retry_after(header: str | None) -> float:
    if not header:
        return 0
    try:
        if header.isdigit():
            return float(int(header))
        return max(0, parsedate_to_datetime(header).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return 0


class WorkerClient(httpx.AsyncClient):
    def __init__(self, *, retries=3, timeout=15, **kwargs):
        if retries < 0 or not 0 < timeout < math.inf:
            raise ValueError("Invalid request retry count or timeout")
        super().__init__(timeout=timeout, **kwargs)
        self.retries = retries
        self.resume_at = 0

    async def get(self, url, **kwargs):
        for attempt in range(self.retries + 1):
            # Another in-flight request can extend the cooldown while we wait.
            while (delay := self.resume_at - time.monotonic()) > 0:
                await asyncio.sleep(delay)
            try:
                response = await super().get(url, **kwargs)
            except httpx.TransportError as exc:
                # Translate before reaching the provider's legacy Tenacity wrapper.
                reason = type(exc).__name__
            else:
                status = response.status_code
                if status not in (408, 429) and status < 500:
                    return response
                reason = f"HTTP {status}"
                wait = retry_after(response.headers.get("Retry-After"))
                self.resume_at = max(self.resume_at, time.monotonic() + wait)
            if attempt == self.retries:
                raise TransientTMDBError(reason)
            await asyncio.sleep(random.uniform(0, min(30, 2 ** attempt)))
