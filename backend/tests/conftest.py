"""Integration tests use a private Unix socket and never use the app database."""
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from sqlalchemy import Integer, JSON, MetaData, create_engine, event
from sqlalchemy.orm import sessionmaker

from app.models.ingestion_job import IngestionJob
from app.models.ingestion_schedule import IngestionSchedule
from app.services.ingestion_scheduler import IngestionScheduler
from app.models.ingestion_backfill import BackfillPlan, BackfillPartition
from app.services.ingestion_job_service import IngestionJobService


@pytest.fixture(scope="session")
def cluster():
    if os.geteuid() == 0 or not all(shutil.which(c) for c in ("initdb", "pg_ctl", "createdb")):
        pytest.skip("Requires PostgreSQL server tools and a non-root user")
    with TemporaryDirectory(dir="/tmp") as root:
        data = root + "/data"
        subprocess.run(["initdb", "-D", data, "-U", "tester", "-A", "trust",
                        "--no-locale", "-E", "UTF8"], check=True)
        control = ["pg_ctl", "-D", data, "-w"]
        log = Path(root) / "log"
        start = subprocess.run(control + [
            "-l", str(log), "-o", f"-k {root} -c listen_addresses='' -p 5432", "start"
        ])
        if start.returncode:
            pytest.fail(log.read_text() if log.exists() else "pg_ctl failed")
        try:
            url = f"postgresql+psycopg2://tester@/postgres?host={root}&port=5432"
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                           cwd=Path(__file__).resolve().parents[1],
                           env=dict(os.environ, DATABASE_URL=url), check=True)
            yield root
        finally:
            subprocess.run(control + ["stop"], check=True)


@pytest.fixture
def postgres_service(cluster):
    name = "jobs_" + uuid4().hex
    subprocess.run(["createdb", "-h", cluster, "-p", "5432", "-U", "tester",
                    "--maintenance-db=template1", "-T", "postgres", name], check=True)
    engine = create_engine(f"postgresql+psycopg2://tester@/{name}?host={cluster}&port=5432",
                           connect_args={"options": "-c statement_timeout=4000"})
    try:
        yield IngestionJobService(sessionmaker(bind=engine, autoflush=False))
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def service(request, tmp_path):
    if request.param == "postgres":
        yield request.getfixturevalue("postgres_service")
        return

    # Exercise transaction and state logic offline. Only PostgreSQL tests locks.
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    table = IngestionJob.__table__.to_metadata(MetaData())
    table.c.id.type = Integer()
    table.c.cursor.type = JSON()
    table.c.discovery_params.type = JSON()

    @event.listens_for(engine, "connect")
    def register_functions(connection, _):
        connection.create_function("btrim", 1, str.strip)
        connection.create_function("jsonb_typeof", 1, lambda x: "object" if x.startswith("{") else "other")

    table.create(engine)
    plans = BackfillPlan.__table__.to_metadata(table.metadata)
    plans.c.discovery_params.type = JSON()
    plans.create(engine)
    BackfillPartition.__table__.to_metadata(table.metadata).create(engine)
    try:
        yield IngestionJobService(sessionmaker(bind=engine, autoflush=False))
    finally:
        engine.dispose()


@pytest.fixture
def scheduler(service):
    if service.sqlite:
        metadata = MetaData()
        IngestionJob.__table__.to_metadata(metadata)
        table = IngestionSchedule.__table__.to_metadata(metadata)
        table.c.id.type = Integer()
        table.c.discovery_params.type = JSON()
        table.create(service.sessions.kw["bind"])
    return IngestionScheduler(service.sessions)
