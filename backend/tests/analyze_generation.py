"""Audit historical paired runs without rewriting their inputs."""
import json
from math import isclose
from pathlib import Path
from statistics import mean, median, pstdev


def audit(path):
    rows = list(map(json.loads, path.read_text().splitlines()))
    workers, = {r["workers"] for r in rows}
    variants = list(dict.fromkeys(r["variant"] for r in rows))
    pairs = {}
    for trial in range(1, 8):
        group = [r for r in rows if r["trial"] == trial]
        k = (trial-1) % len(variants)
        assert [r["variant"] for r in group] == variants[k:]+variants[:k]
        pairs[trial] = {r["variant"]: r["results"] for r in group}
    assert len(rows) == 7*len(variants)
    print(path, workers, variants)
    for scenario in ("ordinary", "large", "duplicate", "prefiltered"):
        for name in variants:
            runs = [p[name][scenario] for p in pairs.values()]
            base = [p["base"][scenario]["rate"] for p in pairs.values()]
            rates = [r["rate"] for r in runs]
            changes = [100*(a/b-1) for a,b in zip(rates, base)]
            residuals = []
            budgets = []
            for r in runs:
                ms = r["ms"]
                assert len(ms) == workers*40 and isclose(r["rate"]*r["elapsed"], len(ms)*20)
                longest = max(sum(ms[i:i+40]) for i in range(0,len(ms),40))
                wall = r["elapsed"]*1000
                residuals.append(wall-longest)
                budgets.append((wall, sum(ms)/workers, longest-sum(ms)/workers, wall-longest))
            print("mean wall, worker, imbalance, remainder ms",
                  *[round(mean(x),3) for x in zip(*budgets)])
            pages = [x for r in runs for x in r["ms"]]
            print(scenario, name, "rate SD delta paired median trials", round(median(rates)),
                  round(pstdev(rates)), round(100*(median(rates)/median(base)-1),2),
                  round(median(changes),2), *map(lambda x: round(x,1),changes),
                  "ms median mean max wall residual", *[round(x,4) for x in
                  (median(pages), mean(pages), max(pages), median([r["elapsed"]*1000 for r in runs]), median(residuals))],
                  "waits deadlocks", sum(r["wait_events"] or 0 for r in runs),sum(r["deadlocks"] or 0 for r in runs))


if __name__ == "__main__":
    for path in sorted(Path("benchmark-results").rglob("phase62*.jsonl")):
        audit(path)
    for path in sorted(Path("benchmark-results").glob("phase62*/workers-*.jsonl")):
        audit(path)
