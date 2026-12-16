from contextlib import contextmanager

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import Entertainment, EntertainmentLog, Rating, User


@contextmanager
def read_session(engine):
    # No commit. PostgreSQL enforces read-only access even if application code changes.
    with engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        with Session(bind=connection, autoflush=False) as db:
            yield db


def catalog(engine, requested):
    with read_session(engine) as db:
        summary = {name: db.scalar(select(func.count()).select_from(model))
                   for name, model in (("entertainment", Entertainment), ("users", User),
                                       ("ratings", Rating), ("logs", EntertainmentLog))}
        provider, media = Entertainment.external_source, Entertainment.media_type
        summary["groups"] = [
            dict(provider=p, media_type=m.value, count=n)
            for p, m, n in db.execute(select(provider, media, func.count())
                                      .group_by(provider, media).order_by(provider, media))
        ]
        users = select(User.id)
        if requested is not None:
            users = users.where(User.id == requested)
        else:
            users = (users.outerjoin(Rating, User.id == Rating.user_id).group_by(User.id)
                     .order_by(func.count(Rating.id).desc(), User.id))
        user_id = db.scalar(users.limit(1))

    summary["database_bytes"] = summary["tables"] = {"status": "unsupported"}
    if engine.dialect.name == "postgresql":
        for key, sql in (
            ("database_bytes", "SELECT pg_database_size(current_database())"),
            ("tables", """
                SELECT c.relname AS name, pg_table_size(c.oid) AS table_bytes,
                       pg_indexes_size(c.oid) AS index_bytes
                FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid
                WHERE n.nspname = current_schema() AND c.relkind = 'r'
                ORDER BY c.relname
            """),
        ):
            try:
                with read_session(engine) as db:
                    result = db.execute(text(sql))
                    summary[key] = (result.scalar_one() if key == "database_bytes" else
                                    [dict(row) for row in result.mappings()
                                     if row["name"] in Entertainment.metadata.tables])
            except SQLAlchemyError:
                summary[key] = {"status": "unavailable"}
    return summary, user_id
