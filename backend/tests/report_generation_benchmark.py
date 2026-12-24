"""Summarize complete Phase 6.2 trial files as Markdown tables."""
import json
from pathlib import Path
from statistics import median, pstdev
import sys

from benchmark_generation_prototypes import SCENARIOS, stats


def report(path):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    workers, = {row["workers"] for row in rows}
    variants = ["base", "global", "final" if any(r["variant"] == "final" for r in rows) else "deferred"]
    samples = {}
    print(f"### {path.name}\n")
    for variant in variants:
        runs = [r for r in rows if r["variant"] == variant]
        if [r["trial"] for r in runs] != list(range(1, 8)):
            raise ValueError(f"Incomplete {variant} trials")
        samples[variant] = [r["results"] for r in runs]
        if variant != "base":
            times = [t for r in samples[variant] for t in r["read_us"]]
            print(f"{variant} snapshot median/p95 {stats(times)} µs.\n")
    print("| Scenario | Variant | Median titles/s | SD | Change | Page median/p95 ms | Waits / total ms | Deadlocks | Bumps |")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for scenario in SCENARIOS:
        for variant, runs in samples.items():
            trials = [r[scenario] for r in runs]
            if any(len(t["ms"]) != 40 * workers for t in trials):
                raise ValueError("Expected 40 measured pages per worker")
            rates = [t["rate"] for t in trials]
            rate = median(rates)
            if variant == "base":
                base = rate
            lat, tail = stats([ms for t in trials for ms in t["ms"]])
            waits = deadlocks = "—"
            if workers > 1:
                events = sum(t["wait_events"] for t in trials)
                duration = sum(sum(t["acquired_ms"]) for t in trials)
                waits = f"{events} / {duration:.2f}"
                deadlocks = sum(t["deadlocks"] for t in trials)
            bumps, = {t.get("increments_per_source_per_page", "—") for t in trials}
            print(f"| {scenario} | {variant} | {rate:.1f} | {pstdev(rates):.1f} | "
                  f"{rate/base-1:+.2%} | {lat:.3f}/{tail:.3f} | {waits} | {deadlocks} | {bumps} |")
    print()


if __name__ == "__main__":
    for filename in sys.argv[1:]:
        report(Path(filename))
