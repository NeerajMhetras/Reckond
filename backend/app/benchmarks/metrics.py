"""Small, dependency-light measurement primitives. Durations are milliseconds in JSON."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from statistics import mean, median, pstdev
from time import perf_counter_ns

from sqlalchemy import event


@dataclass(frozen=True)
class Config:
    iterations: int = 10
    warmups: int = 2
    builds: int = 1
    limit: int = 10
    user_id: int | None = None
    cache: bool = False
    http_local_dev: int | None = None
    concurrency: int = 4

    def __post_init__(self):
        for name, low, high in (("iterations", 1, 1000), ("warmups", 0, 100),
                                ("builds", 1, 20), ("limit", 1, 100), ("concurrency", 1, 8)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name} must be between {low} and {high}")
        if self.user_id is not None and (type(self.user_id) is not int or self.user_id <= 0):
            raise ValueError("user-id must be a positive integer")
        if self.http_local_dev is not None:
            if type(self.http_local_dev) is not int or not 1024 <= self.http_local_dev <= 65535:
                raise ValueError("Expected a local development port between 1024 and 65535")
            if self.iterations + self.warmups > 50:
                raise ValueError("HTTP permits at most 50 requests per mode including warmups")


def stats(values):
    xs = sorted(values)
    n = len(xs)
    if not n:
        return {"status": "insufficient_data", "count": 0}

    def percentile(fraction):
        pos = fraction * (n - 1)
        i = int(pos)
        return xs[i] + (pos - i) * (xs[min(i + 1, n - 1)] - xs[i])

    return dict(status="measured", count=n, min=xs[0], max=xs[-1], mean=mean(xs),
                median=median(xs), stddev=pstdev(xs), p50=percentile(.50),
                p95=percentile(.95), p99=percentile(.99), small_sample=n < 100)


def matrix_info(matrix):
    rows, cols = map(int, matrix.shape)
    cells = rows * cols
    return dict(shape=[rows, cols], nnz=int(matrix.nnz),
                sparsity=1 - matrix.nnz / cells if cells else None,
                storage_bytes=sum(int(a.nbytes) for a in (matrix.data, matrix.indices, matrix.indptr)))


class Stages:
    """Each call closes the preceding interval. No name discards that interval."""
    def __init__(self):
        self.elapsed = Counter()
        self.fallback = False
        self.start = self.previous = perf_counter_ns()

    def __call__(self, name=None, *, fallback=False):
        now = perf_counter_ns()
        if name:
            self.elapsed[name] += now - self.previous
        self.previous = now
        self.fallback |= fallback

    def finish(self, name):
        self.elapsed[name] = perf_counter_ns() - self.start


class SQLSample:
    def __init__(self):
        self.patterns = Counter()
        self.ns = 0

    def before(self, conn, cursor, statement, parameters, context, many):
        # Only retain an opaque fingerprint. Never stringify parameters.
        sql = getattr(context.compiled, "string", statement)
        self.patterns[sha256(sql.encode()).hexdigest()[:16]] += 1
        self.started = perf_counter_ns()

    def after(self, *args):
        self.ns += perf_counter_ns() - self.started


@contextmanager
def sql_sample(connection):
    probe = SQLSample()
    callbacks = [("before_cursor_execute", probe.before), ("after_cursor_execute", probe.after)]
    registered = []
    try:
        for name, callback in callbacks:
            event.listen(connection, name, callback)
            registered.append((name, callback))
        yield probe
    finally:
        for name, callback in registered:
            event.remove(connection, name, callback)


class Measurements:
    def __init__(self):
        self.samples = defaultdict(list)
        self.missing = {}
        self.queries = defaultdict(list)

    def record(self, prefix, stages, sql=None):
        for name, ns in stages.elapsed.items():
            self.samples[f"{prefix}.{name}"].append(ns / 1e6)
        if sql is not None:
            self.queries[prefix].append(sql)

    def unavailable(self, name, reason, status="insufficient_data"):
        self.missing[name] = dict(status=status, count=0, reason=reason)

    def report(self):
        metrics = self.missing | {k: stats(v) for k, v in self.samples.items()}
        sql = {}
        for scope, probes in self.queries.items():
            repeats = Counter()
            for probe in probes:
                repeats |= probe.patterns
            sql[scope] = {
                "statements": stats([sum(p.patterns.values()) for p in probes]),
                "execution_ms": stats([p.ns / 1e6 for p in probes]),
                "cumulative_ms": sum(p.ns for p in probes) / 1e6,
                "potential_n_plus_one": [
                    {"fingerprint": key, "max_per_call": count}
                    for key, count in repeats.most_common() if count >= 3
                ],
            }
        return {"metrics_ms": metrics, "sql": sql}
