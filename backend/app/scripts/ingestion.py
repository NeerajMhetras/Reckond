"""Standalone catalog job CLI."""
import argparse
import asyncio
import json
import logging
import signal
import math
from datetime import datetime, timezone
from threading import Event

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.services.ingestion_diagnostics import diagnose
from app.services.ingestion_errors import database_failure
from app.models.media.entertainment import MediaType
from app.services.ingestion_job_service import IngestionJobService, JobConflict
from app.services.ingestion_worker import IngestionWorker
from app.services.ingestion_scheduler import IngestionScheduler
from app.services.ingestion_backfill import Backfills
from app.services.ingestion_queue import catalog_counts, queue_stats
from app.services.providers.tmdb_discovery import validate
from app.services.providers.tmdb_worker_client import WorkerClient


def show(job):
    if job is None:
        print("No pending job")
    else:
        values = {c.name: getattr(job, c.name) for c in job.__table__.columns}
        print(json.dumps(values, default=lambda dt: dt.astimezone(timezone.utc).isoformat(), indent=2))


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


def add_discovery(command, *, backfill=False):
    command.add_argument("media_type", choices=["movie", "series"])
    if backfill:
        command.set_defaults(endpoint="discover")
    else:
        command.add_argument("--endpoint", choices=["top_rated", "popular", "trending", "discover"],
                             default="top_rated")
        command.add_argument("--time-window", choices=["day", "week"])
    command.add_argument("--start-page", type=int)
    command.add_argument("--pages", "--max-pages", type=int, default=1)
    command.add_argument("--start-date", required=backfill)
    command.add_argument("--end-date", required=backfill)
    command.add_argument("--genres", dest="with_genres", nargs="+", type=int)
    command.add_argument("--language", dest="with_original_language")
    command.add_argument("--sort-by")


def discovery_args(args):
    keys = ("endpoint", "pages", "start_page", "time_window", "start_date", "end_date",
            "with_genres", "with_original_language", "sort_by")
    params = {key: vars(args)[key] for key in keys if vars(args).get(key) is not None}
    media = MediaType(args.media_type)
    validate("TMDB", media, "discover", params)
    return media, params


def poll_schedules(scheduler, args):
    if not 0 < args.poll < math.inf:
        raise ValueError("Polling interval must be positive")
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        try:
            ids = scheduler.run_once()
            if ids or args.once:
                print(json.dumps({"enqueued": ids}), flush=True)
        except SQLAlchemyError as exc:
            reason, retry = database_failure(exc)
            if args.once or not retry:
                raise
            logging.warning("Scheduler: %s", reason)
        if args.once or stop.wait(args.poll):
            break


def add_scheduling(commands):
    schedule = commands.add_parser("schedule").add_subparsers(dest="action", required=True)
    create = schedule.add_parser("create")
    create.add_argument("name")
    add_discovery(create)
    create.add_argument("--interval-seconds", type=int, required=True)
    create.add_argument("--next-run-at", type=datetime.fromisoformat)
    create.add_argument("--disabled", action="store_true")
    schedule.add_parser("list")
    for action in ("enable", "disable"):
        schedule.add_parser(action).add_argument("name")
    scheduler = commands.add_parser("scheduler")
    scheduler.add_argument("--once", action="store_true")
    scheduler.add_argument("--poll", type=float, default=30)
    backfill = commands.add_parser("backfill")
    add_discovery(backfill, backfill=True)
    backfill.add_argument("--window", choices=["month", "year"], default="month")
    backfill.add_argument("--mode", choices=["sample", "exhaustive"], default="sample")
    backfill.add_argument("--dry-run", action="store_true")
    resume = commands.add_parser("backfill-resume")
    resume.add_argument("plan_id")
    for command in (backfill, resume):
        command.add_argument("--limit", type=int, default=settings.INGESTION_BACKFILL_BATCH)
    commands.add_parser("backfill-status").add_argument("plan_id")
    commands.add_parser("jobs").add_argument(
        "--status", choices=["pending", "running", "completed", "failed"], required=True
    )
    commands.add_parser("queue-stats")
    commands.add_parser("catalog-counts")


def scheduling_command(args):
    scheduler = IngestionScheduler()
    if args.command == "scheduler":
        return poll_schedules(scheduler, args)
    if args.command.startswith("backfill"):
        planner = Backfills(scheduler.sessions)
        if args.command == "backfill-resume":
            result = planner.resume(args.plan_id, args.limit)
        elif args.command == "backfill-status":
            result = planner.status(args.plan_id)
        else:
            media, params = discovery_args(args)
            if args.dry_run:
                result = dict(mode=args.mode, coverage="unverified",
                              windows=planner.preview(media, params, args.window, args.mode))
            else:
                result = planner.submit(media, params, args.window, args.mode, args.limit)
        print(json.dumps(result, indent=2))
    elif args.action == "create":
        media, params = discovery_args(args)
        show(scheduler.create(args.name, media, params, args.interval_seconds,
                              next_run_at=args.next_run_at, enabled=not args.disabled))
    elif args.action == "list":
        for schedule in scheduler.list_schedules():
            show(schedule)
    else:
        show(scheduler.set_enabled(args.name, args.action == "enable"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    add_discovery(create)
    add_scheduling(commands)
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
        if args.command in ("schedule", "scheduler") or args.command.startswith("backfill"):
            return scheduling_command(args)
        jobs = IngestionJobService()
        if args.command == "jobs":
            for job in jobs.list_by_status(args.status):
                show(job)
        elif args.command == "queue-stats":
            print(json.dumps(queue_stats(jobs.sessions), indent=2))
        elif args.command == "catalog-counts":
            print(json.dumps(catalog_counts(jobs.sessions), indent=2))
        elif args.command == "create":
            media, params = discovery_args(args)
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
