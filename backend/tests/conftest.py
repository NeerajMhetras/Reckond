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

from postgres_storage import socket_directory
from app.models.ingestion_job import IngestionJob
from app.models.ingestion_schedule import IngestionSchedule
from app.services.ingestion_scheduler import IngestionScheduler
from app.models.ingestion_backfill import BackfillPlan, BackfillPartition
from app.services.ingestion_job_service import IngestionJobService


@pytest.fixture(scope="session")
def cluster():
    if os.geteuid() == 0 or not all(shutil.which(c) for c in ("initdb", "pg_ctl", "createdb")):
        pytest.skip("Requires PostgreSQL server tools and a non-root user")
    with TemporaryDirectory() as root, socket_directory(root) as host:
        data = root + "/data"
        subprocess.run(["initdb", "-D", data, "-U", "tester", "-A", "trust",
                        "--no-locale", "-E", "UTF8"], check=True)
        control = ["pg_ctl", "-D", data, "-w"]
        log = Path(root) / "log"
        start = subprocess.run(control + [
            "-l", str(log), "-o", f"-k {host} -c listen_addresses='' -p 5432", "start"
        ])
        if start.returncode:
            pytest.fail(log.read_text() if log.exists() else "pg_ctl failed")
        try:
            url = f"postgresql+psycopg2://tester@/postgres?host={host}&port=5432"
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                           cwd=Path(__file__).resolve().parents[1],
                           env=dict(os.environ, DATABASE_URL=url), check=True)
            yield host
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


@pytest.fixture
def sql(request):
    if os.geteuid() == 0 or not all(shutil.which(c) for c in ("initdb", "postgres")):
        pytest.skip("Requires PostgreSQL server binaries and a non-root user")
    directory = TemporaryDirectory()
    request.addfinalizer(directory.cleanup)
    data = Path(directory.name) / "data"
    subprocess.run(["initdb", "-D", data, "--no-locale", "-E", "UTF8", "-A", "trust"],
                   check=True)

    def execute(statement, *, rejected_by=None, sqlstate="23514"):
        # Single-user mode accepts blank-line-delimited commands with -j.
        output = subprocess.check_output(
            ["postgres", "--single", "-j", "-D", data, "-c", "log_error_verbosity=verbose",
             "postgres"], input=statement + "\n\n", stderr=subprocess.STDOUT, text=True,
        )
        if rejected_by:
            assert f"ERROR:  {sqlstate}" in output and rejected_by in output, output
        else:
            assert "ERROR:" not in output, output
        return output

    return execute


@pytest.fixture
def seed_tracking():
    """SQLite projection tests have no PostgreSQL tracking triggers."""
    from app.models.recommendation_generation import RecommendationGeneration, RecommendationTrackingEpoch

    def seed(engine):
        with engine.begin() as conn:
            conn.execute(RecommendationTrackingEpoch.__table__.insert(), dict(epoch=uuid4()))
            conn.execute(RecommendationGeneration.__table__.insert(),
                         [dict(name=name, generation=1) for name in ("catalog", "content", "ratings")])
    return seed
