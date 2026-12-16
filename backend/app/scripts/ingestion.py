"""Standalone catalog job CLI."""
import argparse
import asyncio
import json
import logging
import signal

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.services.ingestion_diagnostics import diagnose
from app.services.ingestion_errors import database_failure
from app.models.ingestion_job import IngestionJob
from app.models.media.entertainment import MediaType
from app.services.ingestion_job_service import IngestionJobService, JobConflict
from app.services.ingestion_worker import IngestionWorker, validate
from app.services.providers.tmdb_worker_client import WorkerClient


def show(job):
    if job is None:
        print("No pending job")
    else:
        print(json.dumps({c.name: getattr(job, c.name) for c in IngestionJob.__table__.columns},
                         default=str, indent=2))


async def run(args):
    jobs = IngestionJobService(worker_id=args.worker_id, lease_seconds=args.lease)
    async with WorkerClient(retries=args.request_retries, timeout=args.timeout) as client:
        worker = IngestionWorker(jobs, client, settings.TMDB_API_KEY,
                                 concurrency=args.concurrency, poll_interval=args.poll,
                                 heartbeat_interval=args.heartbeat)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, worker.stop.set)
        logging.getLogger(__name__).info("Worker %s started", jobs.worker_id)
        if args.once:
            result = await worker.run_once()
            show(result)
            return int(result is not None and result.status != "completed" and not worker.stop.is_set())
        await worker.run()
        return 0


async def inspect_page(jobs, job):
    try:
        async with WorkerClient(retries=0) as client:
            worker = IngestionWorker(jobs, client, settings.TMDB_API_KEY)
            return await diagnose(worker, job)
    except httpx.HTTPStatusError as exc:
        print(f"TMDB HTTP {exc.response.status_code}")
    except SQLAlchemyError as exc:
        print(database_failure(exc)[0])
    except Exception as exc:
        # Provider exceptions can include a URL with credentials or raw metadata.
        print(f"Diagnostic failed ({type(exc).__name__})")
    return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("media_type", choices=["movie", "series"])
    create.add_argument("--endpoint", choices=["top_rated", "popular"], default="top_rated")
    create.add_argument("--pages", type=int, default=1)
    create.add_argument("--max-retries", type=int, default=3)
    status = commands.add_parser("status")
    status.add_argument("id", type=int)
    diagnostic = commands.add_parser("diagnose", help="Read-only TMDB page type check")
    diagnostic.add_argument("id", type=int)
    worker = commands.add_parser("worker")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--worker-id")
    worker.add_argument("--lease", type=int, default=90)
    worker.add_argument("--heartbeat", type=float)
    worker.add_argument("--poll", type=float, default=5)
    worker.add_argument("--timeout", type=float, default=15)
    worker.add_argument("--request-retries", type=int, default=3)
    worker.add_argument("--concurrency", type=int, default=5)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # URLs contain the key.
    try:
        if args.command == "worker":
            return asyncio.run(run(args))
        jobs = IngestionJobService()
        if args.command == "create":
            params = {"endpoint": args.endpoint, "pages": args.pages}
            media = MediaType(args.media_type)
            validate("TMDB", media, "discover", params)
            if args.max_retries < 0:
                parser.error("max-retries must be nonnegative")
            show(jobs.create("TMDB", media, "discover", params, max_retries=args.max_retries))
        else:
            job = jobs.get(args.id)
            if job is None:
                parser.error("Job not found")
            if args.command == "diagnose":
                return asyncio.run(inspect_page(jobs, job))
            show(job)
    except SQLAlchemyError as exc:
        parser.error(database_failure(exc)[0])
    except (ValueError, JobConflict) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
