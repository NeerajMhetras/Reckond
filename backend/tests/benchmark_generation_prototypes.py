"""Run with python tests/benchmark_generation_prototypes.py from backend."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
from statistics import median, pstdev, quantiles
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter

import psycopg2

from benchmark_generation_ingestion import SCENARIOS, WARMUPS, page, sample, seed, standalone
from postgres_storage import socket_directory
from generation_prototypes import READS, VARIANTS, schema


@contextmanager
def cluster(variant, workers):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        data = root / "data"
        subprocess.run(["initdb", "-D", data, "-U", "tester", "--no-locale", "-E", "UTF8", "-A", "trust"],
                       check=True, stdout=subprocess.DEVNULL)
        standalone(data, schema(variant)+"\n\n"+seed(workers))
        yield data


@contextmanager
def server(data):
    with socket_directory(data.parent) as host:
        with _server(data, host) as connection:
            yield connection


@contextmanager
def _server(data, host):
    root = data.parent
    log = root / "locks.log"
    log.write_text("")
    ctl = ["pg_ctl", "-D", data, "-w"]
    options = (f"-k {host} -p 5432 -c listen_addresses='' -c log_lock_waits=on "
               "-c deadlock_timeout=1ms -c statement_timeout=30s -c logging_collector=off")
    if subprocess.run(ctl+["-l", log, "-o", options, "start"], stdout=subprocess.DEVNULL).returncode:
        raise RuntimeError(log.read_text())
    try:
        yield dict(host=host, port=5432, dbname="postgres", user="tester"), log
    finally:
        subprocess.run(ctl+["stop"], stdout=subprocess.DEVNULL, check=True)


def parallel(data, batches):
    with server(data) as (dsn, log):
        offset = []
        barrier = Barrier(len(batches), action=lambda: offset.append(log.stat().st_size), timeout=40)

        def run(pages):
            with closing(psycopg2.connect(**dsn)) as db, db.cursor() as cur:
                times = []
                for i, statement in enumerate(pages):
                    if i == WARMUPS:
                        barrier.wait()
                        start = perf_counter()
                    before = perf_counter()
                    cur.execute(statement)
                    if cur.rowcount != 1:
                        raise RuntimeError("Checkpoint rejected")
                    db.commit()
                    if i >= WARMUPS:
                        times.append(1000*(perf_counter()-before))
                return times, start, perf_counter()

        with ThreadPoolExecutor(max_workers=len(batches)) as pool:
            runs = list(pool.map(run, batches))
    elapsed = max(x[2] for x in runs)-min(x[1] for x in runs)
    logs = log.read_bytes()[offset[0]:].decode()
    waits = [float(x) for x in re.findall(r'process \d+ acquired .*? after ([\d.]+) ms', logs)]
    return dict(ms=[t for times, _, _ in runs for t in times], elapsed=elapsed,
                wait_events=logs.count("still waiting for"), acquired_ms=waits,
                deadlocks=logs.count("ERROR:  deadlock detected"))


def trial(variant, workers, pages):
    width = pages + WARMUPS
    results = {}
    with cluster(variant, workers) as data:
        for index, (name, credits) in enumerate(SCENARIOS.items()):
            batches = [[page(w, index*width+i, credits) for i in range(width)] for w in range(1, workers+1)]
            if workers == 1:
                times, elapsed = sample(data, batches[0])
                result = dict(ms=[1000*t for t in times], elapsed=elapsed, wait_events=None,
                              acquired_ms=None, deadlocks=None)
            else:
                result = parallel(data, batches)
            result["rate"] = len(result["ms"])*20/result["elapsed"]
            n = width*workers
            check = f"""SELECT (SELECT count(*) FROM entertainment)={min(index+1,2)*n*20}
                AND (SELECT count(*) FROM ingestion_jobs WHERE version={(index+1)*width})={workers}"""
            if variant != "base":
                per_page = 1 if variant in ("deferred", "final") else 6
                initial = 2 if variant in ("deferred", "final") else 4
                expected = initial + per_page*min(index+1, 2)*n
                check += f""" AND (SELECT count(*) FROM recommendation_generations
                    WHERE name IN ('catalog','content') AND generation={expected})=2"""
                result["increments_per_source_per_page"] = per_page if credits else 0
                if variant == "final":
                    check += " AND NOT EXISTS (SELECT FROM recommendation_pending)"
            if 'correct = "t"' not in standalone(data, check+" AS correct;"):
                raise RuntimeError(f"{variant} {name}: incorrect generation or checkpoint")
            results[name] = result
        if variant != "base":
            output = standalone(data, READS)
            values = re.search(r"read_us ([0-9.,]+)", output)
            if not values:
                raise RuntimeError(output[-1000:])
            results["read_us"] = list(map(float, values[1].split(",")))
    return results


def stats(values):
    return [round(median(values), 4), round(quantiles(values, n=100, method="inclusive")[94], 4)]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--workers", type=int, choices=(1, 2, 4), required=True)
    p.add_argument("--trials", type=int, default=7)
    p.add_argument("--pages", type=int, default=40)
    p.add_argument("--variants", nargs="+", choices=(*VARIANTS, "final"), default=VARIANTS)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if not 2 <= args.trials <= 30 or not 2 <= args.pages <= 1000:
        p.error("Use 2–30 trials and 2–1000 pages")
    samples = {k: [] for k in args.variants}
    order = list(samples)
    with args.output.open("x") as out:
        for i in range(args.trials):
            for variant in order:
                print("trial", i+1, variant, flush=True)
                try:
                    result = trial(variant, args.workers, args.pages)
                except psycopg2.errors.DeadlockDetected:
                    print(json.dumps(dict(trial=i+1, variant=variant, deadlock=True)), file=out)
                    raise
                samples[variant].append(result)
                print(json.dumps(dict(workers=args.workers, trial=i+1, variant=variant,
                                      results=result)), file=out, flush=True)
            order = order[1:]+order[:1]
    for variant, runs in samples.items():
        if variant != "base":
            print(variant, "snapshot us median/p95", stats([t for r in runs for t in r["read_us"]]))
        for scenario in SCENARIOS:
            rates = [r[scenario]["rate"] for r in runs]
            waits = [r[scenario]["wait_events"] for r in runs]
            durations = [sum(r[scenario]["acquired_ms"] or []) for r in runs]
            print(variant, scenario, "ms median/p95", stats([t for r in runs for t in r[scenario]["ms"]]),
                  "rate median/sd", round(median(rates), 2), round(pstdev(rates), 2),
                  "waits", waits, "sum acquired ms", durations if args.workers > 1 else None)


if __name__ == "__main__":
    main()
