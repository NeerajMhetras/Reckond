"""Standalone recommendation performance CLI. No startup registration."""
import argparse
import json
import os
from dataclasses import asdict
from pathlib import Path

from app.benchmarks.metrics import Config, Measurements
from app.benchmarks.network import cache_report, http_report
from app.benchmarks.report import compare, summary, write_json
from app.benchmarks.system import environment


def run(engine, config):
    from app.benchmarks.database import catalog
    from app.benchmarks.service import benchmark_service

    report = dict(schema=1, environment=environment(), config=asdict(config))
    snapshot, uid = catalog(engine, config.user_id)
    report.update(catalog=snapshot, user_id=uid)
    measurements = Measurements()
    state = benchmark_service(engine, config, snapshot, uid, measurements, report)
    report.update(measurements.report())
    report["cache"] = cache_report(config, uid, engine, state)
    del state
    report["http"] = http_report(config)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    bench = commands.add_parser("run")
    for name in ("iterations", "warmups", "builds", "limit", "user_id", "concurrency"):
        bench.add_argument("--" + name.replace("_", "-"), type=int, default=getattr(Config, name))
    bench.add_argument("--cache", action="store_true", help="Read-only Redis/Valkey probes")
    bench.add_argument("--http-local-dev", type=int, metavar="PORT",
                       help="Opt in to authenticated HTTP on a local nonproduction server only")
    bench.add_argument("--output", type=Path)
    validation = commands.add_parser("validate", help="Disposable end-to-end workload")
    mode = validation.add_mutually_exclusive_group(required=True)
    mode.add_argument("--smoke", action="store_true", help="Tiny synthetic fixture, accelerated timers")
    mode.add_argument("--reference", action="store_true", help="Read-only copy of configured PostgreSQL inputs")
    validation.add_argument("--output", type=Path, required=True)
    diff = commands.add_parser("compare")
    diff.add_argument("before", type=Path)
    diff.add_argument("after", type=Path)
    diff.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.command == "run":
        try:
            config = Config(**{key: getattr(args, key) for key in Config.__dataclass_fields__})
        except ValueError as exc:
            parser.error(str(exc))
        if config.http_local_dev and not os.environ.get("RECKOND_BENCHMARK_TOKEN"):
            parser.error("Set RECKOND_BENCHMARK_TOKEN for HTTP benchmarking")
    try:
        if args.command == "validate":
            from app.benchmarks.validation import validate
            if args.output.exists():
                parser.error("Choose a new report path")
            report = validate(args.reference)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x") as output:
                json.dump(report, output, allow_nan=False, indent=2)
            print("Report", args.output)
            return int(bool(report["violations"]))
        if args.command == "compare":
            data = compare(json.loads(args.before.read_text()), json.loads(args.after.read_text()))
            print("Catalog sizes", *data["catalog_sizes"])
            for warning in data["warnings"]:
                print("Warning:", warning)
            for name, row in data["medians"].items():
                delta = row["change_percent"]
                if delta is None:
                    print(f"{name:38} unavailable")
                else:
                    print(f"{name:38} {row['before_ms']:10.4f} -> {row['after_ms']:10.4f} ms  {delta:+.2f}%")
            if args.output:
                write_json(args.output, data)
            return 0

        from app.database.database import engine
        try:
            report = run(engine, config)
        finally:
            engine.dispose()
        destination = args.output or Path("benchmark-results") / (
            report["environment"]["timestamp"].replace(":", "-") + ".benchmark.json"
        )
        write_json(destination, report)
        summary(report)
        print("Report", destination)
        return int(report["http"]["status"] in ("warmup_failed", "request_failed"))
    except Exception as exc:
        # SQLAlchemy and HTTP exceptions can include parameters or credentials.
        parser.exit(1, f"Benchmark failed ({type(exc).__name__}). Check configuration and connectivity.\n")


if __name__ == "__main__":
    raise SystemExit(main())
