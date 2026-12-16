"""One job at a time per process. Database operations run in short-lived sessions."""
import asyncio
import logging
import math
from datetime import date

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.scripts.bulk_import_tmdb import discover_page, fetch_batch
from app.services.bulk_media_service import BulkMediaService
from app.services.ingestion_errors import database_failure
from app.services.ingestion_job_service import IngestionJobService, JobConflict
from app.services.providers.tmdb import TMDBProvider
from app.services.providers.tmdb_discovery import InvalidJob, validate
from app.services.providers.tmdb_worker_client import TransientTMDBError

log = logging.getLogger(__name__)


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

    async def fetch_page(self, media_type, discovery, page):
        ids, total = await discover_page(
            self.client, self.provider.api_key, discovery.path, page, discovery.query
        )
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

    def _commit_page(self, job, items, discovered, cursor, total=None):
        with self.jobs.sessions(expire_on_commit=False) as db, db.begin():
            inserted = self.media.insert_tmdb_batch(db, items, job.media_type)
            # A lost lease or stale version rolls back all writes in this page.
            return self.jobs.update_progress(
                job, db=db, cursor=cursor,
                reported_pages=max(job.reported_pages or 0, total) if total is not None else None,
                items_discovered=job.items_discovered + discovered,
                items_imported=job.items_imported + len(inserted),
                items_skipped=job.items_skipped + discovered - len(inserted),
            )

    async def _execute(self, job):
        page = 1
        try:
            discovery = validate(job.provider, job.media_type, job.job_type, job.discovery_params)
            page = discovery.resume(job.cursor)
            while not job.cursor.get("done") and page <= discovery.last:
                if self.stop.is_set():
                    return await asyncio.to_thread(self.jobs.release, job)
                fetch = asyncio.create_task(self.fetch_page(job.media_type, discovery, page))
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
                cursor = {"page": page + 1, "done": page >= min(total, discovery.last)}
                job = await asyncio.to_thread(self._commit_page, job, items, discovered, cursor, total)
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
