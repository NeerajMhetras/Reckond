"""One job at a time per process. Database operations run in short-lived sessions."""
import asyncio
import logging
import math
from datetime import date

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.models.media.entertainment import MediaType
from app.scripts.bulk_import_tmdb import discover_page, fetch_batch
from app.services.bulk_media_service import BulkMediaService
from app.services.ingestion_errors import database_failure
from app.services.ingestion_job_service import IngestionJobService, JobConflict
from app.services.providers.tmdb import TMDBProvider
from app.services.providers.tmdb_worker_client import TransientTMDBError

log = logging.getLogger(__name__)


class InvalidJob(ValueError):
    pass


def validate(provider, media_type, job_type, params):
    if (provider != "TMDB" or job_type != "discover"
            or media_type not in (MediaType.MOVIE, MediaType.SERIES)):
        raise InvalidJob("Expected TMDB discover job for movie or series")
    if not isinstance(params, dict) or params.keys() - {"pages", "endpoint"}:
        raise InvalidJob("Supported parameters are endpoint and pages")
    endpoint = params.get("endpoint", "top_rated")
    pages = params.get("pages", 1)
    if endpoint not in ("top_rated", "popular"):
        raise InvalidJob("Expected top_rated or popular")
    if type(pages) is not int or not 1 <= pages <= 500:
        raise InvalidJob("Pages must be an integer between 1 and 500")
    return endpoint, pages


class IngestionWorker:
    def __init__(self, jobs: IngestionJobService, client, api_key, *, concurrency=5,
                 poll_interval=5, heartbeat_interval=None):
        self.jobs = jobs
        self.client = client
        self.provider = TMDBProvider(api_key)
        self.media = BulkMediaService()
        self.concurrency = concurrency
        self.poll_interval = poll_interval
        self.heartbeat_interval = (jobs.lease_seconds / 3 if heartbeat_interval is None
                                   else heartbeat_interval)
        if (concurrency < 1 or not 0 < poll_interval < math.inf
                or not 0 < self.heartbeat_interval < jobs.lease_seconds):
            raise ValueError("Use positive intervals and concurrency, heartbeat shorter than lease")
        self.stop = asyncio.Event()

    def _existing(self, ids, media_type):
        with self.jobs.sessions() as db:
            return self.media.get_existing_external_ids(db, ids, media_type)

    async def fetch_page(self, media_type, endpoint, page):
        path = "movie" if media_type == MediaType.MOVIE else "tv"
        ids, total = await discover_page(self.client, self.provider.api_key, path, endpoint, page)
        if type(total) is not int or total < 0 or any(not i.isdecimal() for i in ids):
            raise ValueError("Invalid discovery response")
        existing = await asyncio.to_thread(self._existing, ids, media_type)
        missing = [i for i in ids if i not in existing]
        items = await fetch_batch(missing, media_type, self.provider, self.client,
                                  self.concurrency, strict=True)
        for expected, item in zip(missing, items, strict=True):
            if item["external_id"] != expected:
                raise ValueError("Unexpected TMDB identity")
            released = item.get("release_date")
            item["release_date"] = date.fromisoformat(released) if released else None
        return len(ids), total, items

    def _commit_page(self, job, items, discovered, cursor):
        with self.jobs.sessions(expire_on_commit=False) as db, db.begin():
            inserted = self.media.insert_tmdb_batch(db, items, job.media_type)
            # A lost lease or stale version rolls back all writes in this page.
            return self.jobs.update_progress(
                job, db=db, cursor=cursor,
                items_discovered=job.items_discovered + discovered,
                items_imported=job.items_imported + len(inserted),
                items_skipped=job.items_skipped + discovered - len(inserted),
            )

    async def _execute(self, job):
        page = 1
        try:
            endpoint, pages = validate(job.provider, job.media_type, job.job_type, job.discovery_params)
            page = job.cursor.get("page", 1)
            if (job.cursor.keys() - {"page", "done"}
                    or type(page) is not int or not 1 <= page <= pages + 1
                    or type(job.cursor.get("done", False)) is not bool):
                raise InvalidJob("Invalid page checkpoint")
            while not job.cursor.get("done") and page <= pages:
                if self.stop.is_set():
                    return await asyncio.to_thread(self.jobs.release, job)
                fetch = asyncio.create_task(self.fetch_page(job.media_type, endpoint, page))
                stopping = asyncio.create_task(self.stop.wait())
                try:
                    while True:
                        ready, _ = await asyncio.wait(
                            (fetch, stopping), timeout=self.heartbeat_interval,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if stopping in ready:
                            return await asyncio.to_thread(self.jobs.release, job)
                        if fetch in ready:
                            discovered, total, items = fetch.result()
                            break
                        job = await asyncio.to_thread(self.jobs.heartbeat, job)
                finally:
                    fetch.cancel()
                    stopping.cancel()
                    await asyncio.gather(fetch, stopping, return_exceptions=True)
                cursor = {"page": page + 1, "done": page >= min(total, pages)}
                job = await asyncio.to_thread(self._commit_page, job, items, discovered, cursor)
                page += 1
            return await asyncio.to_thread(self.jobs.complete, job)
        except JobConflict:
            raise
        except Exception as exc:
            retry = isinstance(exc, TransientTMDBError)
            if isinstance(exc, SQLAlchemyError):
                reason, retry = database_failure(exc)
                message = f"Page {page}: {reason}"
            elif isinstance(exc, httpx.HTTPStatusError):
                message = f"TMDB HTTP {exc.response.status_code}"
            elif isinstance(exc, (InvalidJob, TransientTMDBError)):
                message = str(exc)
            else:
                message = f"Page processing failed ({type(exc).__name__})"
            log.warning("Job %s: %s", job.id, message)
            return await asyncio.to_thread(self.jobs.fail_attempt, job, message, retry=retry)

    async def run_once(self):
        await asyncio.to_thread(self.jobs.recover_expired)
        if self.stop.is_set():
            return None
        job = await asyncio.to_thread(self.jobs.claim_next)
        if job is None:
            return None
        log.info("Worker %s claimed job %s", job.worker_id, job.id)
        return await self._execute(job)

    async def run(self):
        while not self.stop.is_set():
            try:
                result = await self.run_once()
                if result and result.status == "completed":
                    continue
            except JobConflict:
                log.warning("Worker lost the job lease or version")
            except SQLAlchemyError as exc:
                log.warning("Polling interrupted: %s", database_failure(exc)[0])
            try:
                await asyncio.wait_for(self.stop.wait(), self.poll_interval)
            except asyncio.TimeoutError:
                pass
