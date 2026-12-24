"""Inspect the first write and estimate the remaining critical section separately from throughput."""
import re
from statistics import median

from benchmark_generation_ingestion import CLOCK, page, standalone
from benchmark_generation_prototypes import cluster


def diagnose(credits):
    with cluster("global", 1) as data:
        first, rest = page(1, 0, credits).split(";", 1)
        trace = standalone(data, f"""BEGIN;

{first};

SELECT string_agg(name,',' ORDER BY name) AS modified FROM recommendation_generations
 WHERE xmin::text=pg_current_xact_id()::text;

SELECT mode, granted FROM pg_locks WHERE pid=pg_backend_pid()
 AND relation='recommendation_generations'::regclass AND mode='RowExclusiveLock';

{rest}

SELECT n_tup_upd FROM pg_stat_xact_user_tables WHERE relname='recommendation_generations';

ROLLBACK;

SELECT count(*) AS remaining FROM pg_locks WHERE pid=pg_backend_pid()
 AND relation='recommendation_generations'::regclass AND mode='RowExclusiveLock';""")
        for field in ("modified", "mode", "granted", "n_tup_upd", "remaining"):
            print(field, re.search(field + r' = "([^"]+)"', trace)[1])
        commands = []
        for i in range(25):
            first, rest = page(1, i, credits).split(";", 1)
            commands.extend(["BEGIN;", first+";", CLOCK, rest, CLOCK, "COMMIT;"])
        out = standalone(data, "\n\n".join(commands))
        ticks = [float(t) for t in re.findall(r'tick = "([0-9.]+)"', out)]
        assert len(ticks) == 50
        print("median ms between first insert and precommit",
              median([(b-a)*1000 for a, b in zip(ticks[::2], ticks[1::2])][5:]))
        commands = []
        for i in range(25, 40):
            commands.append("BEGIN;")
            for stmt in page(1, i, credits).split(";")[:-1]:
                commands.append("EXPLAIN (ANALYZE, COSTS OFF) "+stmt+";")
            commands.append("COMMIT;")
        out = standalone(data, "\n\n".join(commands))
        times = [float(t) for t in re.findall(r'Trigger rec_insert.*?time=([0-9.]+)', out)]
        assert len(times) == 90, out[-2000:]
        print("median ms across all six triggers", median(sum(times[i:i+6]) for i in range(30, 90, 6)))
        print("median ms across last five triggers", median(sum(times[i+1:i+6]) for i in range(30, 90, 6)))


if __name__ == "__main__":
    for size in (5, 50):
        print("credits per type", size)
        diagnose(size)
