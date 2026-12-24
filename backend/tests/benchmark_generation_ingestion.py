"""Paired PostgreSQL page benchmark. No existing DSN or data directory is accepted."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import re
from statistics import median, pstdev, quantiles
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter

import psycopg2

from postgres_storage import socket_directory
from postgres_migrations import migration


BASE, TRACKED = "33dbde472556", "ece1d237e01d"
WARMUPS = 5
CLOCK = "SELECT extract(epoch FROM clock_timestamp()) AS tick;"
SCENARIOS = {"ordinary": 5, "large": 50, "duplicate": 0, "prefiltered": None}


def seed(workers):
    return f"""INSERT INTO people SELECT i,i,'Actor '||i FROM generate_series(1,100) i;
INSERT INTO genres VALUES (1,1,'Genre');
INSERT INTO keywords VALUES (1,1,'Keyword');
INSERT INTO ingestion_jobs(id,provider,job_type,media_type,status,worker_id,lease_expires_at)
 SELECT i,'TMDB','discover','MOVIE','running','fixture',now()+interval '1 hour'
 FROM generate_series(1,{workers}) i;"""


def page(worker, number, credits):
    # Each worker owns disjoint identities. Duplicate pages replay the first
    # page of the ordinary scenario through the conflict path.
    start = worker * 10000000 + (number * 20 if credits else 0)
    ids = f"generate_series({start},{start+19}) i"
    statements = [f"""INSERT INTO entertainment(id,title,media_type,external_source,external_id)
        SELECT i,'Title '||i,'MOVIE','TMDB',i::text FROM {ids} ON CONFLICT DO NOTHING;"""]
    if credits is None:
        statements.clear()  # No missing IDs, just the fenced checkpoint.
    if credits:
        statements.extend([
            f"INSERT INTO movie_details SELECT i,i FROM {ids} ON CONFLICT DO NOTHING;",
            f"INSERT INTO movie_genres SELECT i,1 FROM {ids} ON CONFLICT DO NOTHING;",
            f"INSERT INTO movie_keywords SELECT i,1 FROM {ids} ON CONFLICT DO NOTHING;",
            f"""INSERT INTO movie_cast(movie_id,person_id,character,cast_order)
                SELECT i,j,'Role '||j,j FROM {ids},generate_series(1,{credits}) j ON CONFLICT DO NOTHING;""",
            f"""INSERT INTO movie_crew(movie_id,person_id,department,job)
                SELECT i,j+50,'Department','Job '||j FROM {ids},generate_series(1,{credits}) j
                ON CONFLICT DO NOTHING;""",
        ])
    counter = "items_imported" if credits else "items_skipped"
    statements.append(f"""UPDATE ingestion_jobs SET cursor=jsonb_build_object('page',{number+2}),
        version=version+1,items_discovered=items_discovered+20,{counter}={counter}+20
        WHERE id={worker} AND version={number} AND worker_id='fixture' AND status='running'
        AND lease_expires_at>clock_timestamp();""")
    return "\n".join(statements)


def standalone(data, commands):
    result = subprocess.check_output(
        ["postgres", "--single", "-j", "-D", data, "postgres"], input=commands+"\n\n",
        stderr=subprocess.STDOUT, text=True,
    )
    if "ERROR:" in result or "FATAL:" in result:
        raise RuntimeError(result[-4000:])
    return result


def sample(data, pages):
    commands = []
    for statement in pages:
        commands.extend([CLOCK, "BEGIN;", statement, "COMMIT;", CLOCK])
    output = standalone(data, "\n\n".join(commands))
    ticks = [float(x) for x in re.findall(r'tick = "([0-9.]+)"', output)]
    assert len(ticks) == len(pages)*2
    times = [b-a for a, b in zip(ticks[::2], ticks[1::2])][WARMUPS:]
    return times, sum(times)


def concurrent(root, data, batches):
    with socket_directory(root) as host:
        return _concurrent(root, data, batches, host)


def _concurrent(root, data, batches, host):
    log = root / "waits.log"
    log.write_text("")
    control = ["pg_ctl", "-D", data, "-w"]
    options = f"-k {host} -c listen_addresses='' -c log_lock_waits=on -c deadlock_timeout=1ms"
    if subprocess.run(control+["-l", log, "-o", options, "start"], stdout=subprocess.DEVNULL).returncode:
        raise RuntimeError(log.read_text())
    barrier = Barrier(len(batches), timeout=30)

    def run(pages):
        times = []
        with closing(psycopg2.connect(host=host, user="tester", dbname="postgres", port=5432)) as db:
            with db.cursor() as cur:
                for i, statement in enumerate(pages):
                    if i == WARMUPS:
                        barrier.wait()
                        start = perf_counter()
                    before = perf_counter()
                    cur.execute(statement)
                    db.commit()
                    if i >= WARMUPS:
                        times.append(perf_counter()-before)
                return times, start, perf_counter()

    try:
        with ThreadPoolExecutor(max_workers=len(batches)) as pool:
            results = list(pool.map(run, batches))
    except psycopg2.errors.DeadlockDetected as exc:
        raise RuntimeError("Deadlock detected, trial aborted") from exc
    finally:
        subprocess.run(control+["stop"], check=True, stdout=subprocess.DEVNULL)
    elapsed = max(end for _, _, end in results) - min(start for _, start, _ in results)
    return [t for times, _, _ in results for t in times], elapsed, log.read_text().count("still waiting for")


def trial(schema, tracked, pages, workers):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        data = root / "data"
        subprocess.run(["initdb", "-D", data, "-U", "tester", "--no-locale", "-E", "UTF8", "-A", "trust"],
                       stdout=subprocess.DEVNULL, check=True)
        standalone(data, schema+"\n\n"+seed(workers))
        width = pages + WARMUPS
        results = {}
        for index, (scenario, credits) in enumerate(SCENARIOS.items()):
            batches = [[page(w, index*width+i, credits) for i in range(width)] for w in range(1, workers+1)]
            if workers == 1:
                times, elapsed = sample(data, batches[0])
                waits = None
            else:
                times, elapsed, waits = concurrent(root, data, batches)
            results[scenario] = dict(ms=[t*1000 for t in times], titles_per_second=len(times)*20/elapsed,
                                     waits=waits)
            n = width * workers
            check = f"""SELECT (SELECT count(*) FROM entertainment)={min(index+1,2)*n*20}
                AND (SELECT sum(version) FROM ingestion_jobs)={(index+1)*n}"""
            if tracked:
                expected = 4 + 6 * min(index+1, 2)*n
                check += f""" AND (SELECT count(*) FROM recommendation_generations
                    WHERE name IN ('catalog','content') AND generation={expected})=2"""
            if 'correct = "t"' not in standalone(data, check+" AS correct;"):
                raise RuntimeError("Unexpected fixture, checkpoint or generation totals")
        return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, choices=(1, 2, 4), default=1)
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--pages", type=int, default=30)
    args = parser.parse_args()
    if not 2 <= args.trials <= 30 or not 2 <= args.pages <= 1000:
        parser.error("Use 2–30 trials and 2–1000 pages")
    schemas = [migration("upgrade", rev) for rev in (BASE, TRACKED)]
    samples = [[], []]
    for i in range(args.trials):
        for tracked in (i % 2, 1-i % 2):
            samples[tracked].append(trial(schemas[tracked], tracked, args.pages, args.workers))
    for scenario in SCENARIOS:
        rates = []
        for runs in samples:
            ms = [t for run in runs for t in run[scenario]["ms"]]
            rate = [run[scenario]["titles_per_second"] for run in runs]
            rates.append(median(rate))
            print(json.dumps(dict(scenario=scenario, revision=(BASE, TRACKED)[len(rates)-1],
                                  n=len(ms), median_ms=median(ms), p95_ms=quantiles(ms, n=100, method="inclusive")[94],
                                  titles_per_second=median(rate), throughput_sd=pstdev(rate), trials=rate,
                                  lock_waits=[run[scenario]["waits"] for run in runs],
                                  deadlocks=0 if args.workers > 1 else None)))
        print(scenario, "throughput change %", 100*(rates[1]/rates[0]-1))


if __name__ == "__main__":
    main()
