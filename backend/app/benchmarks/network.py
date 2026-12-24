"""Optional read-only cache probes and authenticated loopback HTTP timings."""
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter_ns
from uuid import uuid4

import httpx

from .metrics import stats


def measure_cache(client, key, config):
    from app.recommendation.cache import decode

    metrics = {}
    for kind, target in (("miss", f"reckond:benchmark:absent:{uuid4().hex}"), ("hit", key)):
        samples = []
        for i in range(-config.warmups, config.iterations):
            start = perf_counter_ns()
            raw = client.get(target)
            if raw is not None:
                decode(target, raw)
            duration = perf_counter_ns() - start
            if (raw is None) != (kind == "miss"):
                break
            if i >= 0:
                samples.append(duration / 1e6)
        metrics[kind] = stats(samples) if samples else {
            "status": "unavailable", "reason": "expected cache state not observed", "count": 0
        }
    return metrics


def cache_report(config, uid, engine, state):
    if not config.cache:
        return {"status": "disabled"}
    if uid is None:
        return {"status": "insufficient_data"}
    import redis
    from app.core.redis import new_client
    from app.recommendation.cache import policy
    from app.recommendation.generations import request_snapshot
    from app.recommendation.lifecycle import input_session

    with input_session(engine) as db:
        snapshot, rated = request_snapshot(db, uid)
        decision = policy(snapshot, rated, state)
    if decision.identity is None:
        return {"status": "unavailable", "reason": "ineligible model state"}
    try:
        with new_client() as client:
            metrics = measure_cache(client, decision.identity.key(), config)
            full = all(m["count"] == config.iterations for m in metrics.values())
            return {"status": "measured" if full else "partial", "metrics_ms": metrics}
    except (redis.RedisError, ValueError, OSError):
        return {"status": "unavailable", "reason": "cache connection or decoding failed"}


def http_report(config, *, transport=None):
    if config.http_local_dev is None:
        return {"status": "disabled"}
    from app.recommendation.cache import CACHE_HEADER, OUTCOMES, ROUTE_LIMIT

    token = os.environ.get("RECKOND_BENCHMARK_TOKEN")
    if not token:
        raise ValueError("Set RECKOND_BENCHMARK_TOKEN for HTTP benchmarking")
    url = f"http://127.0.0.1:{config.http_local_dev}/recommendations/for-you"
    report = {"metrics_ms": {}, "responses": {}, "cache_outcomes": {}, "route_limit": ROUTE_LIMIT}
    with httpx.Client(transport=transport, trust_env=False, follow_redirects=False,
                      timeout=15, limits=httpx.Limits(max_connections=config.concurrency)) as client:
        def request(_):
            start = perf_counter_ns()
            try:
                response = client.get(url, headers={"Authorization": "Bearer " + token})
                elapsed = (perf_counter_ns() - start) / 1e6
                outcome = response.headers.get(CACHE_HEADER)
                if response.status_code != 200 or outcome not in OUTCOMES:
                    outcome = "unknown"
                return str(response.status_code), elapsed, outcome
            except (httpx.HTTPError, UnicodeError):
                return "transport_error", None, "unknown"

        for mode, workers in (("sequential", 1), ("concurrent", config.concurrency)):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                warm = list(pool.map(request, range(config.warmups)))
                if any(code != "200" for code, _, _ in warm):
                    report["status"] = "warmup_failed"
                    report["warmup_responses"] = dict(Counter(code for code, _, _ in warm))
                    break
                results = list(pool.map(request, range(config.iterations)))
            report["responses"][mode] = dict(Counter(code for code, _, _ in results))
            report["cache_outcomes"][mode] = dict(Counter(outcome for _, _, outcome in results))
            successes = [ms for code, ms, _ in results if code == "200"]
            report["metrics_ms"][mode] = stats(successes) if successes else {"status": "failed", "count": 0}
            if len(successes) != len(results):
                report["status"] = "request_failed"
                break
        else:
            report["status"] = "measured"
    return report
