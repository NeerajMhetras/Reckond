"""Private, short-lived services for the integration benchmark and pytest."""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import time

import httpx
from jose import jwt
import redis
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Entertainment, User
from app.recommendation.generations import global_snapshot, user_snapshot
from app.recommendation.lifecycle import input_session

ROOT = Path(__file__).resolve().parents[2]
KINDS = ("content", "collaborative")
PATH = "/recommendations/for-you"


def until(probe, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(.025)
    raise TimeoutError("Private service or model did not become ready")


def clone(source, destination):
    """Only export recommendation inputs. Never import credentials or tracking state."""
    tables = set("""entertainment people genres keywords authors platforms movie_details
        series_details book_details game_details movie_genres series_genres movie_keywords
        series_keywords movie_cast movie_crew series_cast series_crew book_authors
        game_platforms ratings entertainment_logs""".split())
    with input_session(source) as src, destination.begin() as dst:
        if src.scalar(sa.text("SHOW transaction_read_only")) != "on":
            raise RuntimeError("Reference must be read-only")
        users = [dict(id=i, username=f"user{i}", email=f"{i}@example.invalid", password_hash="!")
                 for i in src.scalars(sa.select(User.id))]
        if not users:
            raise ValueError("Empty reference")
        dst.execute(sa.insert(User), users)
        with src.connection().connection.cursor() as reader, dst.connection.cursor() as writer:
            for table in Entertainment.metadata.sorted_tables:
                if table.name not in tables:
                    continue
                columns = ",".join(f'"{c.name}"' for c in table.columns)
                sql = f'COPY "{table.name}" ({columns})'
                with TemporaryFile() as data:
                    reader.copy_expert(sql + " TO STDOUT", data)
                    data.seek(0)
                    writer.copy_expert(sql + " FROM STDIN", data)
                tables.remove(table.name)
        if tables:
            raise RuntimeError("Missing reference tables")
        for name in ("entertainment", "movie_details", "ratings", "entertainment_logs", "users"):
            dst.exec_driver_sql(f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), "
                                f"coalesce(max(id),0)+1,false) FROM {name}")
    with destination.begin() as db:
        db.exec_driver_sql("ANALYZE")


class Lab:
    def __init__(self, stack, fast=False):
        self.stack = stack
        root = Path(stack.enter_context(TemporaryDirectory()))
        self.host = host = Path(stack.enter_context(TemporaryDirectory(dir="/tmp")))
        # libpq hostaddr can take precedence over even an explicit socket host.
        if os.environ.get("PGHOSTADDR") or os.environ.get("PGSERVICE"):
            raise ValueError("Unset PGHOSTADDR and PGSERVICE for private services")
        data = root / "pg"
        subprocess.run(["initdb", "-D", data, "-U", "tester", "-A", "trust",
                        "--no-locale", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL)
        ctl = ["pg_ctl", "-D", data, "-w"]
        subprocess.run(ctl + ["-l", root / "log", "-o", f"-k {host} -c listen_addresses='' -p 5432",
                              "start"], check=True, stdout=subprocess.DEVNULL)
        stack.callback(subprocess.run, ctl + ["-m", "fast", "stop"], check=True, stdout=subprocess.DEVNULL)
        url = f"postgresql+psycopg2://tester@/postgres?host={host}&port=5432"
        cache = f"unix://{host}/redis.sock"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.upper().startswith("RECOMMENDATION_REFRESH")}
        self.env.update(DATABASE_URL=url, REDIS_URL=cache, VALKEY_URL=cache,
                        SECRET_KEY=secrets.token_hex(32), ALGORITHM="HS256",
                        RECOMMENDATION_CACHE_TTL="300")
        from app.core.config import RefreshSettings
        self.settings = RefreshSettings()
        if fast:
            self.settings = RefreshSettings(poll_seconds=.05, content_debounce=.05,
                                            collaborative_debounce=.05)
        for name, value in self.settings.model_dump().items():
            self.env["RECOMMENDATION_REFRESH__" + name.upper()] = str(value)
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "b642df19a702"],
                       cwd=ROOT, env=self.env, check=True, stdout=subprocess.DEVNULL)
        self.engine = sa.create_engine(url)
        stack.callback(self.engine.dispose)
        self.cache = stack.enter_context(redis.Redis.from_url(cache, decode_responses=True,
                                                              socket_timeout=.5))
        self.server = None
        stack.callback(self.offline)
        self.online()

    def online(self):
        binary = shutil.which("valkey-server") or shutil.which("redis-server")
        self.server = subprocess.Popen([binary, "--port", "0", "--unixsocket", str(self.host / "redis.sock"),
                                        "--unixsocketperm", "700",
                                        "--save", "", "--appendonly", "no"], cwd=self.host,
                                       stdout=subprocess.DEVNULL)

        def ready():
            if self.server.poll() is not None:
                raise RuntimeError("Cache exited")
            try:
                return self.cache.ping()
            except redis.RedisError:
                return False
        until(ready, 10)

    def offline(self):
        if self.server and self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait()
                raise

    def auth(self, uid):
        from app.core.security import Principal
        with Session(self.engine) as db:
            principal = Principal(uid, user_snapshot(db, uid).account_revision)
        token = jwt.encode(dict(principal.claims(), type="access", exp=int(time.time()) + 3600),
                           self.env["SECRET_KEY"], algorithm="HS256")
        return {"Authorization": "Bearer " + token}

    def snapshot(self):
        with Session(self.engine) as db:
            return global_snapshot(db)

    def worker(self, *holds):
        return Worker(self, holds)


class Worker:
    def __init__(self, lab, holds):
        self.lab = lab
        self.path = lab.host / secrets.token_hex(4)
        self.path.mkdir()
        for name in holds:
            self.hold(name)
        self.process = subprocess.Popen([sys.executable, "-m", "app.benchmarks.validation_worker",
                                         self.path], env=lab.env, cwd=ROOT, stdout=subprocess.DEVNULL)
        self.client = httpx.Client(transport=httpx.HTTPTransport(uds=str(self.path / "http")),
                                   base_url="http://private", timeout=40)
        lab.stack.callback(self.close)
        until(lambda: self.status() and (self.path / "http").exists())
        self.client.get("/").raise_for_status()

    def hold(self, name):
        (self.path / ("entered-" + name)).unlink(missing_ok=True)
        (self.path / ("hold-" + name)).touch()

    def entered(self, name):
        until(lambda: (self.path / ("entered-" + name)).exists())

    def release(self, name):
        (self.path / ("hold-" + name)).unlink(missing_ok=True)

    def status(self):
        if self.process.poll() is not None:
            raise RuntimeError("Worker exited")
        data = self.path / "status"
        return json.loads(data.read_text()) if data.exists() else {}

    def current(self, timeout=120):
        target = self.lab.snapshot()

        def caught_up():
            state = self.status()
            for kind, generation in zip(KINDS, (target.content_generation, target.ratings_generation)):
                row = state[kind]
                if (row["published_epoch"] != str(target.epoch) or row["published"] != generation
                        or row["active"] or row["freshness"] != "current"):
                    return False
            return state
        return until(caught_up, timeout)

    def close(self):
        self.client.close()
        if self.process.poll() is None:
            (self.path / "stop").touch()
            for gate in self.path.glob("hold-*"):
                gate.unlink(missing_ok=True)
            try:
                self.process.wait(timeout=45)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
                raise
        if self.process.returncode or not (self.path / "clean").exists():
            raise RuntimeError("Unclean worker shutdown")


def ingest(engine, first, count=1):
    """Run the production fenced page commit with offline provider data."""
    from sqlalchemy.orm import sessionmaker
    from app.models.media.entertainment import MediaType
    from app.services.ingestion_job_service import IngestionJobService
    from app.services.ingestion_worker import IngestionWorker

    jobs = IngestionJobService(sessionmaker(bind=engine, autoflush=False))
    jobs.create("TMDB", MediaType.MOVIE, "discover")
    page = [{"external_id": str(i), "title": f"Validation Cosmos {i}"}
            for i in range(first, first + count)]
    job = IngestionWorker(jobs, None, "fake")._commit_page(
        jobs.claim_next(), page, count, {"page": 2, "done": True}, 1)
    committed = time.monotonic()
    if job.items_imported != count:
        raise RuntimeError("Unexpected ingestion count")
    jobs.complete(job)
    return committed
