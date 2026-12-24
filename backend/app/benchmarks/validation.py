"""Bounded end-to-end extension of the recommendation benchmark."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import time

import httpx
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Entertainment, Rating, User
from app.models.media.entertainment import MediaType
from app.recommendation.cache import CACHE_HEADER, OUTCOMES, policy
from app.recommendation.generations import request_snapshot
from app.recommendation.lifecycle import input_session
from .database import catalog
from .isolated import Lab, PATH, clone, ingest, until
from .metrics import Config, Measurements, stats
from .network import measure_cache
from .service import benchmark_service
from .system import environment


def traffic(workers, headers, concurrency, count, path=PATH, *, spacing=0):
    def request(i):
        if spacing:
            time.sleep(max(0, start_wave + (i // concurrency) * spacing - time.monotonic()))
        client = workers[i % len(workers)].client
        start = time.monotonic()
        try:
            response = client.get(path, headers=headers[i % len(headers)] if path == PATH else {})
            elapsed = (time.monotonic() - start) * 1000
            if response.status_code != 200:
                return str(response.status_code), None
            if path != PATH:
                return ("overlap" if response.headers.get("x-lab-work") == "overlap" else "other"), elapsed
            outcome = response.headers.get(CACHE_HEADER)
            if outcome not in OUTCOMES:
                return "unknown", None
            return outcome, elapsed
        except httpx.HTTPError:
            return "transport_error", None

    with ThreadPoolExecutor(concurrency) as pool:
        start_wave = time.monotonic()
        rows = list(pool.map(request, range(count)))
        end = time.monotonic()
    successes = [ms for _, ms in rows if ms is not None]
    outcomes = Counter(code for code, _ in rows)
    return dict(concurrency=concurrency, observations=count, elapsed_s=end-start_wave,
                successful_rps=len(successes)/(end-start_wave), errors=count-len(successes),
                outcomes=dict(outcomes), ms=stats(successes),
                by_outcome_ms={key: stats(ms for code, ms in rows if code == key and ms is not None)
                               for key in outcomes})


def publication(state, kind, commit, generation):
    """Correlate a commit with coordinator events on the same host monotonic clock."""
    events = [e for e in state["events"] if e["kind"] == kind and e["at"] >= commit]
    finish = next(e for e in events if e["event"] == "model_build_finished"
                  and e["published"] >= generation)
    start = finish["at"] - finish["duration"]
    poll = next((e["at"] for e in events if e["event"] == "model_target_observed"
                 and e["desired"] >= generation and e["at"] <= start), None)
    return dict(target=generation, published=finish["published"],
                poll_s=poll-commit if poll else None,
                observed_to_start_s=start-poll if poll else None,
                build_s=finish["duration"], commit_to_publication_s=finish["at"]-commit)


def seed(engine):
    with Session(engine) as db, db.begin():
        users = [User(username=f"test{i}", email=f"{i}@example.invalid", password_hash="!")
                 for i in range(4)]
        titles = [Entertainment(title=f"Cosmos Forest {i}", media_type=MediaType.MOVIE)
                  for i in range(32)]
        db.add_all(users + titles)
        db.flush()
        for i, user in enumerate(users):
            for j in range(4):
                db.add(Rating(user_id=user.id, entertainment_id=titles[i+j].id, rating=9-j))


def rate(engine):
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE ratings SET rating=CASE WHEN rating=9 THEN 8 ELSE 9 END "
                           "WHERE id=(SELECT min(id) FROM ratings)")
    return time.monotonic()


def assess(report):
    service = report["service"]
    metrics = service["metrics_ms"]
    http = report["http"]
    fresh = report["freshness"]
    initial, final = report["workers"][0]["initial"], report["workers"][0]["peaks"]
    reference = (report["reference"] and 9000 <= service["catalog"]["entertainment"] <= 11000
                 and service["service"].get("path") == "hybrid")
    checks = {}

    def check(name, value, limit):
        status = "pending" if not reference or value is None else "passed" if value <= limit else "failed"
        checks[name] = dict(value=value, limit=limit, status=status)

    for percentile, limit in zip(("p50", "p95", "p99"), (167.35, 250, 350)):
        check("warm_ms_" + percentile, metrics.get("service.warm", {}).get(percentile), limit)
    check("content_build_ms_p50", metrics.get("content.build", {}).get("median"), 8000)
    check("redis_ms_p95", report["redis"]["hit"].get("p95"), 5)
    check("initial_rss_mib", initial.get("rss"), 500)
    check("peak_rss_mib", final.get("rss"), 650)
    check("light_ms_p95", http["light"]["by_outcome_ms"].get("overlap", {}).get("p95"), 100)
    for source, limit in (("content", 30), ("collaborative", 10)):
        check(source + "_isolated_s_p95",
              stats(row["commit_to_publication_s"] for row in fresh[source]).get("p95"), limit)
    check("sustained_first_s", fresh["sustained"]["first"]["commit_to_publication_s"], 90)
    return checks


def exercise(lab, reference):
    n = 100 if reference else 8
    config = Config(iterations=n, builds=3 if reference else 1)
    snapshot, uid = catalog(lab.engine, None)
    with Session(lab.engine) as db:
        users = db.scalars(sa.select(Rating.user_id).distinct().order_by(Rating.user_id).limit(8)).all()
    if len(users) < 2:
        raise ValueError("Multiple rated users required")
    headers = [lab.auth(i) for i in dict.fromkeys([uid] + users)]
    service = dict(catalog=snapshot)
    measurements = Measurements()
    state = benchmark_service(lab.engine, config, snapshot, uid, measurements, service)
    with input_session(lab.engine) as db:
        key = policy(*request_snapshot(db, uid), state).identity.key()
    del state
    service.update(measurements.report())
    http, fresh, workers = {}, {}, []
    report = dict(schema="integration-1", reference=reference, environment=environment(),
                  settings=lab.settings.model_dump(), users=len(headers), service=service,
                  http=http, freshness=fresh, workers=workers)
    a = lab.worker()
    initial = a.current()
    http["prime"] = traffic([a], headers, 1, len(headers))
    report["redis"] = measure_cache(lab.cache, key, config)
    for c in (1, 4, 8):
        http[f"warm_{c}"] = traffic([a], headers[:1], c, n)
    http["multi_user"] = traffic([a], headers, 8, n)
    lab.offline()
    http["outage"] = traffic([a], headers, 4, n)
    lab.online()
    http["recovery_prime"] = traffic([a], headers, 1, len(headers))
    http["recovery"] = traffic([a], headers, 4, n)
    checkpoints = report["replacement_memory_mib"] = []

    def record(kind, commit):
        start = time.monotonic()
        probe = traffic([a], headers[:1], 1, 1)
        current = a.current()
        row = publication(current, kind, commit, current[kind]["published"])
        recovery = traffic([a], headers[:1], 1, 1)
        row["degraded_window_s"] = row["commit_to_publication_s"] if (
            probe["outcomes"] == {"bypass": 1} and recovery["outcomes"] == {"miss": 1}) else None
        row.update(first_probe=probe["outcomes"], recovered_probe=recovery["outcomes"],
                   probe_offset_s=start-commit, recovery_confirmed_s=time.monotonic()-commit)
        checkpoints.append(current["memory"])
        return row

    fresh["collaborative"] = [record("collaborative", rate(lab.engine))
                              for _ in range(5 if reference else 2)]
    burst = [rate(lab.engine) for _ in range(10)]
    fresh["burst"] = record("collaborative", burst[-1])
    fresh["burst"]["write_span_s"] = burst[-1]-burst[0]
    fresh["content"] = [record("content", ingest(lab.engine, 900000000+i))
                        for i in range(3 if reference else 2)]

    # Pause after input collection. Keep induced waits separate from natural timings.
    a.hold("content")
    first = ingest(lab.engine, 900000100)
    a.entered("content")
    version = lab.snapshot().content_generation
    second = ingest(lab.engine, 900000101)
    with ThreadPoolExecutor(2) as pool:
        load = pool.submit(traffic, [a], headers, 8, n)
        a.release("content")
        http["light"] = traffic([a], [], 1, n, "/")
        http["replacement"] = load.result()
    current = a.current()
    fresh["gated"] = [publication(current, "content", first, version),
                      publication(current, "content", second, version+1)]

    # One page every two seconds spans the default maximum batch interval.
    before = lab.snapshot()
    commits = []
    rounds = 35 if reference else 4
    with ThreadPoolExecutor(1) as pool:
        for i in range(rounds):
            if i:
                time.sleep(2 if reference else .06)
            if i == 0:
                load = pool.submit(traffic, [a], headers, 8, n, spacing=5.5 if reference else 0)
            commits.append(ingest(lab.engine, 910000000 + i*20, 20))
            rate(lab.engine)
        http["writes"] = load.result()
    current = a.current()
    after = lab.snapshot()
    if (after.content_generation-before.content_generation != rounds
            or after.ratings_generation-before.ratings_generation != rounds):
        raise RuntimeError("Unexpected generation delta")
    fresh["sustained"] = dict(pages=rounds, titles_per_page=20, span_s=commits[-1]-commits[0],
                              first=publication(current, "content", commits[0], before.content_generation+1),
                              last=publication(current, "content", commits[-1], after.content_generation))

    b = lab.worker()
    second_initial = b.current()
    http["shared_prime"] = traffic([a], headers, 1, len(headers))
    aggregate_peak = Counter()
    with ThreadPoolExecutor(1) as pool:
        load = pool.submit(traffic, [a, b], headers, 8, n)
        while True:
            left, right = a.status()["memory"], b.status()["memory"]
            for k in left.keys() & right.keys():
                aggregate_peak[k] = max(aggregate_peak[k], left[k] + right[k])
            if load.done():
                break
            time.sleep(.05)
        http["two_workers"] = load.result()
    report["aggregate_load_peak_mib"] = dict(aggregate_peak)
    commit = rate(lab.engine)
    fresh["both"] = [publication(w.current(), "collaborative", commit,
                                  lab.snapshot().ratings_generation) for w in (a, b)]
    for worker, ready in ((a, initial), (b, second_initial)):
        def idle():
            row = worker.status()
            return row if not any(row["active"].values()) and not row["retired_alive"] else None
        row = until(idle, 10)
        workers.append(dict(initial=ready["memory"], final=row["memory"], peaks=row["peaks"], idle=row["active"],
                            retired_alive=row["retired_alive"], events=row["events"]))
    report["aggregate_ready_mib"] = {k: sum(w["final"][k] for w in workers)
                                     for k in workers[0]["final"].keys() & workers[1]["final"].keys()}
    for w, data in zip((a, b), workers):
        w.close()
        data["timings_ms"] = json.loads((w.path / "timings").read_text())
    report["targets"] = assess(report)
    report["violations"] = violations(report)
    return report


def violations(report):
    problems = []
    if report["redis"]["hit"]["count"] != report["http"]["warm_1"]["observations"]:
        problems.append("redis:missing_confirmed_hits")
    for name, row in report["http"].items():
        if row["errors"]:
            problems.append(name + ":request_error")
        expected = {"warm_1": "hit", "warm_4": "hit", "warm_8": "hit",
                    "outage": "read_failure", "recovery": "hit", "two_workers": "hit",
                    "multi_user": "hit", "prime": "miss"}.get(name)
        if expected and row["outcomes"] != {expected: row["observations"]}:
            problems.append(name + ":unexpected_cache_outcome")
    for worker in report["workers"]:
        for kind in ("content", "collaborative"):
            if (worker["peaks"].get("build_" + kind) != 1
                    or worker["peaks"].get("outstanding_" + kind) != 1):
                problems.append(kind + ":build_count")
    for row in report["freshness"]["gated"]:
        if row["target"] != row["published"]:
            problems.append("content:unexpected_intermediate_generation")
    for row in (report["freshness"]["content"] + report["freshness"]["collaborative"]
                + [report["freshness"]["burst"]]):
        if row["first_probe"] != {"bypass": 1}:
            problems.append("refresh:degraded_probe_not_confirmed")
        if row["recovered_probe"] != {"miss": 1}:
            problems.append("refresh:unexpected_recovery")
    return problems


def validate(reference):
    with ExitStack() as stack:
        lab = Lab(stack, fast=not reference)
        if reference:
            from app.database.database import engine
            stack.callback(engine.dispose)
            clone(engine, lab.engine)
        else:
            seed(lab.engine)
        return exercise(lab, reference)
