"""Persist a bounded calendar cursor and associate partitions with shared queue jobs."""
import calendar
from collections import Counter
from datetime import timedelta

from sqlalchemy import select

from app.core.config import settings
from app.models.ingestion_backfill import BackfillPlan as Plan, BackfillPartition as Part
from app.models.ingestion_job import IngestionJob as Job
from app.services.ingestion_queue import Admission, acquire, digest, discovery_key
from app.services.providers.tmdb_discovery import parse_date, validate


def windows(start, end, period):
    first, last = parse_date(start), parse_date(end)
    if first > last or period not in ("month", "year"):
        raise ValueError("Expected ordered dates and a month or year window")
    while True:
        month = first.month if period == "month" else 12
        boundary = first.replace(month=month, day=calendar.monthrange(first.year, month)[1])
        through = min(boundary, last)
        yield first.isoformat(), through.isoformat()
        if through == last:
            break
        first = through + timedelta(days=1)


def plan_key(media, params, period, mode):
    discovery = validate("TMDB", media, "discover", params)
    if params.get("endpoint") != "discover" or not {"start_date", "end_date"} <= params.keys():
        raise ValueError("Backfill requires discover and both date bounds")
    if period not in ("month", "year") or mode not in ("sample", "exhaustive"):
        raise ValueError("Invalid backfill period or mode")
    if mode == "exhaustive" and discovery.first != 1:
        raise ValueError("Exhaustive backfills must start on page 1")
    return digest([discovery_key(media, params), period, mode])


def bisect(part):
    middle = part.start_date + timedelta(days=(part.end_date - part.start_date).days // 2)
    part.split = True
    return [Part(plan_id=part.plan_id, start_date=part.start_date, end_date=middle),
            Part(plan_id=part.plan_id, start_date=middle + timedelta(days=1), end_date=part.end_date)]


class Backfills:
    def __init__(self, sessions, max_pending=settings.INGESTION_MAX_PENDING,
                 max_active=settings.INGESTION_MAX_ACTIVE):
        self.sessions = sessions
        self.max_pending = max_pending
        self.max_active = max_active

    @staticmethod
    def preview(media, params, period, mode):
        plan_key(media, params, period, mode)
        return [dict(params, start_date=first, end_date=last)
                for first, last in windows(params["start_date"], params["end_date"], period)]

    def submit(self, media, params, period, mode, limit):
        key = plan_key(media, params, period, mode)
        return self.resume(key, limit, initial=Plan(
            id=key, media_type=media, discovery_params=params, period=period, mode=mode,
            next_date=parse_date(params["start_date"]),
        ))

    def resume(self, key, limit, *, initial=None):
        if type(limit) is not int or not 1 <= limit <= settings.INGESTION_BACKFILL_BATCH:
            raise ValueError(f"Batch size must be between 1 and {settings.INGESTION_BACKFILL_BATCH}")
        with self.sessions() as db, db.begin():
            acquire(db, wait=True)
            plan = db.get(Plan, key)
            if plan is None:
                if initial is None:
                    raise ValueError("Unknown plan")
                plan = initial
                db.add(plan)
                db.flush()
            queue = Admission(db, self.max_pending, self.max_active)
            ready = db.scalars(select(Part).where(Part.plan_id == key, Part.job_id.is_(None))
                               .order_by(Part.start_date).limit(limit)).all()
            if plan.mode == "exhaustive" and len(ready) < limit and queue.capacity > 0:
                budget = validate("TMDB", plan.media_type, "discover", plan.discovery_params).last
                oversized = db.scalars(
                    select(Part).join(Job, Job.id == Part.job_id)
                    .where(Part.plan_id == key, Part.split.is_(False),
                           Part.start_date < Part.end_date, Job.status == "completed",
                           Job.reported_pages > budget)
                    .order_by(Part.start_date).limit((limit - len(ready) + 1) // 2)
                )
                for part in oversized:
                    children = bisect(part)
                    db.add_all(children)
                    ready.extend(children)
            ids = []
            linked = 0
            deferred = False
            for index in range(limit):
                if index < len(ready):
                    part = ready[index]
                elif plan.next_date is not None:
                    end = plan.discovery_params["end_date"]
                    start, through = next(windows(plan.next_date.isoformat(), end, plan.period))
                    part = Part(plan_id=key, start_date=parse_date(start), end_date=parse_date(through))
                    db.add(part)
                    plan.next_date = None if through == end else part.end_date + timedelta(days=1)
                else:
                    break
                params = dict(plan.discovery_params, start_date=part.start_date.isoformat(),
                              end_date=part.end_date.isoformat())
                job_id, created = queue.admit(plan.media_type, params, historical=True)
                if job_id is None:
                    deferred = True
                    break
                part.job_id = job_id
                if created:
                    ids.append(job_id)
                else:
                    linked += 1
            return dict(plan_id=key, mode=plan.mode, enqueued=ids, linked=linked,
                        deferred=deferred, next_date=plan.next_date.isoformat() if plan.next_date else None)

    def status(self, key):
        with self.sessions() as db:
            plan = db.get(Plan, key)
            if plan is None:
                raise ValueError("Unknown plan")
            request = validate("TMDB", plan.media_type, "discover", plan.discovery_params)
            counts = Counter()
            issues = []
            rows = db.execute(
                select(Part, Job.status, Job.reported_pages, Job.cursor)
                .outerjoin(Job, Job.id == Part.job_id).where(Part.plan_id == key)
                .order_by(Part.start_date, Part.end_date)
            )
            for part, status, total, cursor in rows:
                if part.split:
                    counts["split"] += 1
                    continue
                reason = None
                if status != "completed":
                    state = status or "waiting"
                elif total is None:
                    state, reason = "partial", "unknown page count"
                elif total > request.last:
                    reason = "provider page limit" if total > 500 else "configured page budget"
                    state = ("needs_split" if plan.mode == "exhaustive" and part.start_date < part.end_date
                             else "partial")
                elif request.first != 1 or not cursor.get("done") or cursor.get("page", 1) - 1 < total:
                    state, reason = "partial", "unvisited pages"
                else:
                    state = "covered"
                counts[state] += 1
                if reason or state == "failed":
                    issues.append(dict(start=str(part.start_date), end=str(part.end_date),
                                       job_id=part.job_id, pages=total, reason=reason or "failed"))
            if plan.next_date or counts["waiting"] or counts["needs_split"]:
                coverage = "resume_required"
            elif counts["running"] or counts["pending"]:
                coverage = "in_progress"
            elif issues or not counts["covered"]:
                coverage = "partial"
            elif plan.mode == "sample":
                coverage = "sampled"
            else:
                coverage = "complete"
            return dict(plan_id=key, mode=plan.mode, coverage=coverage, counts=dict(counts),
                        next_date=plan.next_date.isoformat() if plan.next_date else None,
                        issues=issues)
