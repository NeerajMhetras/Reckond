import json
from types import SimpleNamespace

import httpx
import pytest

from app.benchmarks.validation import publication, traffic, violations
from app.recommendation.cache import CACHE_HEADER
from app.scripts.benchmark import main


def test_traffic_requires_observed_outcomes_and_redacts():
    def send(request):
        code = request.headers["authorization"]
        if code == "down":
            raise httpx.ConnectError("private")
        return httpx.Response(500 if code == "fail" else 200, headers={CACHE_HEADER: code},
                              text="private body")

    with httpx.Client(transport=httpx.MockTransport(send), base_url="http://private") as client:
        headers = [{"Authorization": x} for x in ["hit", "miss", "secret", "fail", "down", "bypass"]]
        data = traffic([SimpleNamespace(client=client)], headers, 4, 6)
    assert data["errors"] == 3
    assert data["ms"]["count"] == 3
    assert data["by_outcome_ms"]["hit"]["count"] == 1
    assert data["outcomes"] == dict(hit=1, miss=1, bypass=1, unknown=1, transport_error=1, **{"500": 1})
    assert "private" not in json.dumps(data) and "secret" not in json.dumps(data)


def test_publication_uses_published_generation_and_separates_poll():
    state = {"events": [
        dict(event="model_target_observed", kind="content", at=3, desired=100),
        dict(event="model_build_finished", kind="collaborative", at=4, published=105, duration=1),
        dict(event="model_build_finished", kind="content", at=15, published=100, desired=105, duration=2),
        dict(event="model_build_finished", kind="content", at=19, published=105, duration=3),
    ]}
    old = publication(state, "content", 1, 100)
    assert old["poll_s"] == 2 and old["observed_to_start_s"] == 10
    next_build = publication(state, "content", 14, 105)
    assert next_build["commit_to_publication_s"] == 5
    assert next_build["poll_s"] is None


def test_validation_requires_explicit_mode_and_preserves_history(tmp_path, monkeypatch):
    path = tmp_path / "report.json"
    args = ["validate", "--output", str(path)]
    with pytest.raises(SystemExit):
        main(args)
    monkeypatch.setattr("app.benchmarks.validation.validate", lambda ref: {"violations": [], "ref": ref})
    assert main(args + ["--smoke"]) == 0
    with pytest.raises(SystemExit):
        main(args + ["--reference"])
    assert json.loads(path.read_text())["ref"] is False


def test_validation_flags_incompatible_outcomes_and_work():
    data = dict(redis={"hit": {"count": 1}}, workers=[{"peaks": {"build_content": 2,
                "build_collaborative": 1, "outstanding_collaborative": 1, "outstanding_content": 1}}], http={"warm_1": dict(errors=0, observations=1,
                outcomes={"bypass": 1})}, freshness=dict(gated=[dict(target=3, published=4)],
                content=[], collaborative=[], burst=dict(first_probe={"bypass": 1},
                recovered_probe={"miss": 1})))
    assert violations(data) == ["warm_1:unexpected_cache_outcome", "content:build_count",
                                "content:unexpected_intermediate_generation"]
