"""Socket-free diagnostics only. Times in microseconds, including clock probe overhead."""
import re
from statistics import median, quantiles

from benchmark_generation_ingestion import CLOCK, page, standalone
from benchmark_generation_prototypes import cluster


def measure(data, statements, count):
    commands = []
    for i in range(count + 20):
        commands.extend(["BEGIN;", CLOCK])
        for sql in statements(i):
            commands.extend([sql, CLOCK])
    output = standalone(data, "\n\n".join(commands))
    ticks = [round(float(x)*1e6) for x in re.findall(r'tick = "([0-9.]+)"', output)]
    width = len(statements(0))+1
    assert len(ticks) == width*(count+20)
    for j in range(width-1):
        values = [ticks[k+1]-ticks[k] for k in range(width*20+j, len(ticks), width)]
        print(median(values), quantiles(values, n=100, method="inclusive")[94], end=" | ")
    print()


def profile(variant):
    with cluster(variant, 1) as data:
        print(variant, "ordinary execute / commit")
        measure(data, lambda i: [page(1, i, 5), "COMMIT;"], 200)
        print("duplicate execute / commit")
        measure(data, lambda i: [page(1, i+220, 0), "COMMIT;"], 2000)
        assert 'ok = "t"' in standalone(data, "SELECT version=2240 AS ok FROM ingestion_jobs;")
        if variant == "base":
            return
        insert = page(1, 0, 0).split(";")[0]+";"
        plan = standalone(data, "\n\n".join(["EXPLAIN ANALYZE "+insert]*520))
        calls = re.findall(r"Trigger rec_insert: time=([0-9.]+) calls=1", plan)
        assert len(calls) == plan.count("Tuples Inserted: 0") == plan.count("Conflicting Tuples: 20") == 520
        print("warm trigger ms", median(map(float, calls[20:])))
        plan = plan[:plan.index("calls=1")+7]
        print(*[line for line in plan.splitlines() if "Trigger" in line or "Tuples" in line])
        marker = """INSERT INTO recommendation_pending VALUES
          (pg_current_xact_id(),'catalog'),(pg_current_xact_id(),'content')
          ON CONFLICT (owner,source) DO NOTHING;"""
        print("probe / marker / repeat / force deferred / commit")
        measure(data, lambda i: [";", marker, marker, "SET CONSTRAINTS rec_flush IMMEDIATE;", "COMMIT;"], 1000)
        print("two updates / commit")
        measure(data, lambda i: ["".join(
            f"UPDATE recommendation_generations SET generation=generation+1, updated_at=clock_timestamp() WHERE name='{s}';"
            for s in ("catalog", "content")), "COMMIT;"], 1000)


if __name__ == "__main__":
    for name in ("base", "final", "final", "base"):
        profile(name)
