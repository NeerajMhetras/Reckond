"""Optional read-only cache probes and authenticated loopback HTTP timings."""
import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter_ns
from uuid import uuid4

import httpx

from .metrics import stats


def measure_cache(client, key, config):
    metrics = {}
    for kind, target in (("miss", f"reckond:benchmark:absent:{uuid4().hex}"), ("hit", key)):
        samples = []
        for i in range(-config.warmups, config.iterations):
            start = perf_counter_ns()
            raw = client.get(target)
            if raw is not None:
                json.loads(raw)
            duration = perf_counter_ns() - start
            if (raw is None) != (kind == "miss"):
                break
            if i >= 0:
                samples.append(duration / 1e6)
        metrics[kind] = stats(samples) if samples else {
            "status": "unavailable", "reason": "expected cache state not observed", "count": 0
        }
    return metrics


def cache_report(config, uid):
    if not config.cache:
        return {"status": "disabled"}
    if uid is None:
        return {"status": "insufficient_data"}
    import redis
    from app.core.cache import recommendation_cache_key
    from app.core.config import settings

    try:
        with redis.Redis.from_url(settings.REDIS_URL or settings.VALKEY_URL,
                                  decode_responses=True, socket_timeout=2,
                                  socket_connect_timeout=2) as client:
            metrics = measure_cache(client, recommendation_cache_key(uid), config)
            full = all(m["count"] == config.iterations for m in metrics.values())
            return {"status": "measured" if full else "partial", "metrics_ms": metrics}
    except (redis.RedisError, ValueError, OSError):
        return {"status": "unavailable", "reason": "cache connection or decoding failed"}


def http_report(config, *, transport=None):
    if config.http_local_dev is None:
        return {"status": "disabled"}
    token = os.environ.get("RECKOND_BENCHMARK_TOKEN")
    if not token:
        raise ValueError("Set RECKOND_BENCHMARK_TOKEN for HTTP benchmarking")
    url = f"http://127.0.0.1:{config.http_local_dev}/recommendations/for-you"
    report = {"metrics_ms": {}, "responses": {}, "route_limit": 10}
    with httpx.Client(transport=transport, trust_env=False, follow_redirects=False,
                      timeout=15, limits=httpx.Limits(max_connections=config.concurrency)) as client:
        def request(_):
            start = perf_counter_ns()
            try:
                response = client.get(url, headers={"Authorization": "Bearer " + token})
                return str(response.status_code), (perf_counter_ns() - start) / 1e6
            except (httpx.HTTPError, UnicodeError):
                return "transport_error", None

        for mode, workers in (("sequential", 1), ("concurrent", config.concurrency)):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                warm = list(pool.map(request, range(config.warmups)))
                if any(code != "200" for code, _ in warm):
                    report["status"] = "warmup_failed"
                    report["warmup_responses"] = dict(Counter(code for code, _ in warm))
                    break
                results = list(pool.map(request, range(config.iterations)))
            report["responses"][mode] = dict(Counter(code for code, _ in results))
            successes = [ms for code, ms in results if code == "200"]
            report["metrics_ms"][mode] = stats(successes) if successes else {"status": "failed", "count": 0}
            if len(successes) != len(results):
                report["status"] = "request_failed"
                break
        else:
            report["status"] = "measured"
    return report
