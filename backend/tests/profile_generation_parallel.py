"""Long diagnostic runs with per-worker timings, separate from the acceptance harness."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
from statistics import median
from threading import Barrier
from time import perf_counter, time

import psycopg2

from benchmark_generation_ingestion import WARMUPS, page
from benchmark_generation_prototypes import cluster, server


def profile(data, workers, offset, count, credits):
    batches = [[page(w, offset+i, credits) for i in range(count+WARMUPS)]
               for w in range(1, workers+1)]
    with server(data) as (dsn, log):
        epoch_offset = time() - perf_counter()
        barrier = Barrier(workers, timeout=60)

        def run(batch):
            with closing(psycopg2.connect(**dsn)) as db, db.cursor() as cur:
                samples = []
                for i, sql in enumerate(batch):
                    if i == WARMUPS:
                        barrier.wait()
                        start = perf_counter()
                    before = perf_counter()
                    cur.execute(sql)
                    if cur.rowcount != 1:
                        raise RuntimeError("Rejected checkpoint")
                    middle = perf_counter()
                    db.commit()
                    end = perf_counter()
                    if i >= WARMUPS:
                        samples.append([(before-start)*1000, (middle-before)*1000, (end-middle)*1000])
                return dict(pid=db.get_backend_pid(), start=start, end=end, samples=samples)

        with ThreadPoolExecutor(workers) as pool:
            runs = list(pool.map(run, batches))
        with closing(psycopg2.connect(**dsn)) as db, db.cursor() as cur:
            cur.execute("SELECT count(*) FROM ingestion_jobs WHERE version=%s", (offset+count+WARMUPS,))
            assert cur.fetchone() == (workers,)
            cur.execute("SELECT count(*) FROM entertainment")
            assert cur.fetchone() == (workers*20*(offset or count+WARMUPS),)
            cur.execute("SELECT to_regclass('recommendation_pending')")
            if cur.fetchone()[0]:
                cur.execute("SELECT count(*) FROM recommendation_pending")
                assert cur.fetchone() == (0,)
                cur.execute("SELECT generation FROM recommendation_generations WHERE name IN ('catalog','content')")
                assert cur.fetchall() == [(2+workers*(offset or count+WARMUPS),)]*2
    elapsed = max(r["end"] for r in runs)-min(r["start"] for r in runs)
    return dict(epoch_offset=epoch_offset, rate=workers*count*20/elapsed, runs=runs, log=log.read_text())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workers", type=int, choices=(2, 4))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with args.output.open("x") as out:
        for trial in range(8):
            for variant in (("base", "final") if trial%2 == 0 else ("final", "base")):
                with cluster(variant, args.workers) as data:
                    for case, offset, count, credits in (("ordinary", 0, 400, 5),
                                                         ("duplicate", 400+WARMUPS, 4000, 0)):
                        result = profile(data, args.workers, offset, count, credits)
                        print(json.dumps(dict(trial=trial+1, variant=variant, scenario=case,
                                              workers=args.workers, **result)), file=out, flush=True)
                        print(trial+1, variant, case, round(result["rate"]),
                              "median execute/commit ms", *[median(s[j] for r in result["runs"]
                                                                  for s in r["samples"]) for j in (1, 2)])
