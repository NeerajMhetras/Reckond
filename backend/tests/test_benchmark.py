import json
from threading import Barrier, Lock
from unittest.mock import patch

import httpx
import pytest
from scipy.sparse import csr_matrix
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from app.benchmarks.metrics import Config, matrix_info, sql_sample, stats
from app.benchmarks.network import http_report, measure_cache
from app.benchmarks.report import compare, write_json
from app.models import Entertainment, Rating, User
from app.models.media.entertainment import MediaType
from app.recommendation.lifecycle import ModelManager
from app.recommendation import content_engine as content
from app.scripts.benchmark import main, run


@pytest.fixture
def isolated(seed_tracking):
    engine = create_engine("sqlite://")
    metadata = Entertainment.metadata
    metadata.create_all(engine, tables=[
        table for table in metadata.tables.values()
        if not table.name.startswith(("ingestion_", "backfill_"))
    ])
    try:
        seed_tracking(engine)
        yield engine
    finally:
        engine.dispose()


def seed(engine, users):
    with Session(engine) as db, db.begin():
        for i in range(1, 5):
            db.add(Entertainment(id=i, title=f"Ocean exploration {i}", media_type=MediaType.MOVIE,
                                 external_source="test", external_id=str(i)))
        for i in range(1, users + 1):
            db.add(User(id=i, username=f"private{i}", email=f"private{i}@example.test",
                        password_hash="redacted-secret"))
            for item, rating in [(1, 10), (2, 1), (3, 9)]:
                if i == 1 and item == 3:
                    continue
                db.add(Rating(user_id=i, entertainment_id=item, rating=rating))


def test_statistics():
    result = stats([4, 1, 2, 3])
    assert result["count"] == 4 and result["min"] == 1 and result["max"] == 4
    assert result["mean"] == result["median"] == result["p50"] == 2.5
    assert result["stddev"] == pytest.approx(1.25 ** .5)
    assert result["p95"] == pytest.approx(3.85)
    assert result["p99"] == pytest.approx(3.97)
    assert result["small_sample"] and not stats(range(100))["small_sample"]
    assert stats([]) == {"status": "insufficient_data", "count": 0}
    assert stats([7])["stddev"] == 0


def test_sparse_only(monkeypatch):
    matrix = csr_matrix(([2., 3.], ([0, 5], [1, 9])), shape=(10, 100000))
    monkeypatch.setattr(csr_matrix, "toarray", lambda *a, **kw: pytest.fail("dense conversion"))
    data = matrix_info(matrix)
    assert data["storage_bytes"] == matrix.data.nbytes + matrix.indices.nbytes + matrix.indptr.nbytes
    assert data["shape"] == [10, 100000] and data["nnz"] == 2
    assert data["sparsity"] == pytest.approx(1 - 2 / 1000000)
    assert matrix_info(csr_matrix((0, 0)))["sparsity"] is None


@pytest.mark.parametrize("options", [
    {"iterations": 0}, {"warmups": -1}, {"limit": 101}, {"user_id": 0},
    {"concurrency": 9}, {"builds": 0}, {"iterations": True}, {"http_local_dev": 443},
    {"http_local_dev": "example.org"}, {"http_local_dev": 8000, "iterations": 49},
])
def test_config_limits(options):
    with pytest.raises(ValueError):
        Config(**options)


def test_sql_cleanup_and_redaction(isolated):
    with isolated.connect() as conn:
        for _ in range(2):
            with pytest.raises(RuntimeError), sql_sample(conn) as probe:
                for _ in range(3):
                    conn.execute(text("select :secret"), {"secret": "private-value"})
                raise RuntimeError("injected")
            assert not event.contains(conn, "before_cursor_execute", probe.before)
            assert not event.contains(conn, "after_cursor_execute", probe.after)
            conn.execute(text("select 1"))
            assert sum(probe.patterns.values()) == 3
            assert probe.ns > 0 and "private-value" not in str(probe.patterns)


def test_empty(isolated):
    report = run(isolated, Config(iterations=1, warmups=0))
    assert report["catalog"]["entertainment"] == 0
    assert report["catalog"]["database_bytes"]["status"] == "unsupported"
    assert report["models"]["content"]["status"] == "insufficient_data"
    assert report["service"]["status"] == "insufficient_data"
    assert report["metrics_ms"]["service.warm"]["count"] == 0
    assert report["http"]["status"] == report["cache"]["status"] == "disabled"


def test_insufficient_ratings_and_fallback(isolated):
    seed(isolated, 1)
    report = run(isolated, Config(iterations=1, warmups=0))
    assert report["metrics_ms"]["collaborative.similarity"]["status"] == "insufficient_data"
    assert report["metrics_ms"]["collaborative.generation"]["count"] == 0
    with Session(isolated) as db, db.begin():
        db.add(User(id=8, username="no-ratings", email="empty@example.test", password_hash="secret"))
    report = run(isolated, Config(iterations=1, warmups=0, user_id=8))
    assert report["service"]["path"] == "popularity"
    assert report["service"]["fallback"] == "cold_start"
    assert report["metrics_ms"]["hybrid.ranking"]["count"] == 0
    assert report["metrics_ms"]["service.warm"]["count"] == 1


def test_real_engines_json_and_comparison(isolated, tmp_path):
    seed(isolated, 4)
    cfg = Config(iterations=2, warmups=1, user_id=1, limit=2)
    report = run(isolated, cfg)
    assert report["service"]["path"] == "hybrid"
    assert report["catalog"]["ratings"] == 11
    assert report["models"]["collaborative"]["users"] == 4
    assert report["models"]["content"]["matrix"]["shape"][0] == 4
    assert report["metrics_ms"]["content.metadata_load"]["count"] == 1
    for key in ("content.similarity", "content.preference", "collaborative.generation",
                "collaborative.similarity", "collaborative.candidate_retrieval",
                "hybrid.normalize_combine", "hybrid.seen_filter", "hybrid.ranking",
                "hybrid.content_selection", "hybrid.database_retrieval",
                "hybrid.media_serialization", "service.response_json", "service.warm"):
        assert report["metrics_ms"][key]["count"] == 2, key
    assert report["sql"]["service"]["statements"]["count"] == 2
    assert report["sql"]["service"]["statements"]["min"] >= 3
    path = tmp_path / "run.json"
    write_json(path, report)
    assert "redacted-secret" not in path.read_text() and "private1" not in path.read_text()
    copy = json.loads(path.read_text())
    assert copy == report
    copy["metrics_ms"]["service.warm"]["median"] *= 1.5
    copy["catalog"]["entertainment"] *= 2
    delta = compare(report, copy)
    assert delta["catalog_sizes"] == [4, 8]
    assert delta["medians"]["service.warm"]["change_percent"] == pytest.approx(50)
    assert main(["compare", str(path), str(path), "--output", str(tmp_path / "diff.json")]) == 0


def test_failure_cleanup(isolated):
    seed(isolated, 1)
    manager = ModelManager(isolated)
    manager.initialize()
    original = manager.capture()
    assert original.content.model and original.collaborative.model
    returned = []
    event.listen(isolated, "checkin", lambda *args: returned.append(True))
    with patch.object(content, "build_content_model", side_effect=RuntimeError("private")):
        with pytest.raises(RuntimeError):
            run(isolated, Config())
    assert manager.capture() is original
    assert len(returned) >= 2


def test_cache_read_only():
    from app.recommendation.cache import encode
    class Cache:
        def get(self, key):
            return encode(key, []) if key == "existing" else None
    cfg = Config(iterations=2, warmups=1)
    result = measure_cache(Cache(), "existing", cfg)
    assert result["hit"]["count"] == result["miss"]["count"] == 2
    assert measure_cache(Cache(), "absent", cfg)["hit"]["status"] == "unavailable"


def test_http_bounded_concurrency(monkeypatch):
    monkeypatch.setenv("RECKOND_BENCHMARK_TOKEN", "secret-bearer")
    calls = active = peak = 0
    guard = Lock()
    pair = Barrier(2)

    def handle(request):
        nonlocal calls, active, peak
        assert request.url.host == "127.0.0.1" and request.url.path == "/recommendations/for-you"
        assert request.headers["Authorization"] == "Bearer secret-bearer"
        with guard:
            calls += 1
            concurrent = calls > 6
            active += 1
            peak = max(active, peak)
        if concurrent:
            pair.wait(timeout=3)
        with guard:
            active -= 1
        return httpx.Response(200, json=[], headers={"X-Recommendation-Cache": "hit" if concurrent else "miss"})

    cfg = Config(iterations=4, warmups=2, concurrency=2, http_local_dev=8000)
    result = http_report(cfg, transport=httpx.MockTransport(handle))
    assert result["metrics_ms"]["concurrent"]["count"] == 4
    assert result["metrics_ms"]["sequential"]["count"] == 4
    assert result["cache_outcomes"] == {"sequential": {"miss": 4}, "concurrent": {"hit": 4}}
    assert calls == 12 and peak == 2 and "secret-bearer" not in json.dumps(result)


def test_http_auth_failure(monkeypatch):
    cfg = Config(http_local_dev=8000, iterations=1, warmups=1)
    monkeypatch.delenv("RECKOND_BENCHMARK_TOKEN", raising=False)
    with pytest.raises(ValueError):
        http_report(cfg)
    monkeypatch.setenv("RECKOND_BENCHMARK_TOKEN", "test")
    result = http_report(cfg, transport=httpx.MockTransport(lambda req: httpx.Response(401)))
    assert result["status"] == "warmup_failed" and not result["metrics_ms"]


def test_cli_isolated_report_and_redacted_failure(isolated, tmp_path, capsys):
    seed(isolated, 4)
    dest = tmp_path / "baseline.benchmark.json"
    with patch("app.database.database.engine", isolated):
        assert main(["run", "--iterations", "1", "--warmups", "0", "--output", str(dest)]) == 0
    report = json.loads(dest.read_text())
    assert report["user_id"] == 2  # Most ratings, then the lowest ID.
    assert report["sql"]["service"]["statements"]["count"] == 1
    assert report["environment"]["timestamp"].endswith("+00:00")
    assert "service.warm" in capsys.readouterr().out
    with (patch("app.database.database.engine", isolated),
          patch("app.scripts.benchmark.run", side_effect=RuntimeError("raw-password")),
          pytest.raises(SystemExit) as exit_code):
        main(["run"])
    assert exit_code.value.code == 1
    assert "raw-password" not in capsys.readouterr().err


def test_observation_keeps_recommendations_identical(isolated):
    from app.benchmarks.metrics import Stages
    from app.benchmarks.service import isolated_models
    from app.recommendation.recommender import recommend_for_user

    seed(isolated, 4)
    with isolated_models(isolated) as manager, Session(isolated) as db:
        manager.initialize()
        state = manager.capture()
        original = recommend_for_user(db, 1, state=state)
        observed = recommend_for_user(db, 1, state=state, _mark=Stages())
        assert observed == original and len(observed) == 2


def test_unavailable_vocabulary(isolated):
    with Session(isolated) as db, db.begin():
        db.add(Entertainment(title="the", media_type=MediaType.MOVIE))
    report = run(isolated, Config(iterations=1, warmups=0))
    assert report["models"]["content"]["status"] == "insufficient_data"
    assert "matrix" not in report["models"]["content"]
