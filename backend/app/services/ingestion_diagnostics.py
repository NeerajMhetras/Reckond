"""Read-only probes of normalized TMDB fields against installed PostgreSQL types."""
import json
from collections import defaultdict
from enum import Enum

from sqlalchemy import inspect, text
from sqlalchemy.exc import DataError

from app.models.media.common.genre import Genre
from app.models.media.common.keyword import Keyword
from app.models.media.common.person import Person
from app.models.media.entertainment import Entertainment, MediaType
from app.models.media.movie.cast import MovieCast
from app.models.media.movie.crew import MovieCrew
from app.models.media.movie.movie import MovieDetails
from app.models.media.series.cast import SeriesCast
from app.models.media.series.crew import SeriesCrew
from app.models.media.series.series import SeriesDetails
from app.services.ingestion_errors import database_failure
from app.services.providers.tmdb_discovery import InvalidJob, validate


def _fields(items, media_type):
    movie = media_type == MediaType.MOVIE
    details = MovieDetails if movie else SeriesDetails
    groups = defaultdict(list)

    def add(model, row, names):
        for name in names:
            value = row.get(name)
            if value is not None:
                if isinstance(value, Enum):
                    value = value.name
                groups[model.__table__].append((external_id, name, value))

    for item in items:
        external_id = item["external_id"]
        add(Entertainment, item, ("title", "description", "poster_url", "backdrop_url",
                                  "release_date", "language", "external_id", "external_source"))
        add(details, item, ("runtime", "budget", "revenue") if movie else
            ("series_type", "animation_type", "number_of_seasons", "number_of_episodes"))
        for key, model in (("genres", Genre), ("keywords", Keyword)):
            for row in item.get(key, []):
                add(model, row, ("external_id", "name"))
        for key, model, names in (
            ("cast", MovieCast if movie else SeriesCast, ("character", "cast_order")),
            ("crew", MovieCrew if movie else SeriesCrew, ("department", "job")),
        ):
            for row in item.get(key, []):
                add(Person, row, ("external_id", "name"))
                add(model, row, names)
    return groups


def _probe(db, statement, table, fields):
    # PostgreSQL enforces the composite type's lengths and integer widths.
    # Bisect only failing groups, rolling each error back to a savepoint.
    payload = json.dumps([{name: value} for _, name, value in fields], default=str)
    try:
        with db.begin_nested():
            db.scalar(statement, {"payload": payload})
        return []
    except DataError as exc:
        if len(fields) == 1:
            external_id, name, value = fields[0]
            reason, _ = database_failure(exc)
            if isinstance(value, str):
                columns = inspect(db.connection()).get_columns(table.name, schema=table.schema)
                column = next(c for c in columns if c["name"] == name)
                reason += f" ({len(value)} characters, installed type {column['type']})"
            return [f"TMDB {external_id} {table.name}.{name}: {reason}"]
    mid = len(fields) // 2
    return (_probe(db, statement, table, fields[:mid])
            + _probe(db, statement, table, fields[mid:]))


def check_types(sessions, media_type, items):
    findings = []
    with sessions() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        for table, fields in _fields(items, media_type).items():
            # Table identifiers come exclusively from local SQLAlchemy metadata.
            name = db.get_bind().dialect.identifier_preparer.format_table(table)
            statement = text(
                f"SELECT count(*) FROM jsonb_populate_recordset(CAST(NULL AS {name}), "
                "CAST(:payload AS jsonb))"
            )
            findings.extend(_probe(db, statement, table, fields))
    return findings


async def diagnose(worker, job):
    discovery = validate(job.provider, job.media_type, job.job_type, job.discovery_params)
    page = discovery.resume(job.cursor)
    if job.cursor.get("done") or page > discovery.last:
        raise InvalidJob("No valid uncommitted page")
    count, _, items = await worker.fetch_page(job.media_type, discovery, page)
    print(f"Page {page}: {count} discovered, {len(items)} missing from catalog")
    findings = check_types(worker.jobs.sessions, job.media_type, items)
    for finding in findings:
        print(finding)
    if not findings:
        print("No type mismatch found in current missing metadata.")
    return int(bool(findings))
