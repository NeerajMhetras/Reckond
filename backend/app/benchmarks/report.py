import json
from pathlib import Path


def write_json(path, data):
    payload = json.dumps(data, indent=2, sort_keys=True, allow_nan=False)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload + "\n", encoding="utf-8")


def metrics(report):
    yield from report["metrics_ms"].items()
    for scope in ("cache", "http"):
        for name, metric in report.get(scope, {}).get("metrics_ms", {}).items():
            yield f"{scope}.{name}", metric
    for name, probe in report.get("sql", {}).items():
        yield f"sql.{name}", probe["execution_ms"]


def compare(before, after):
    if before["schema"] != after["schema"]:
        raise ValueError("Incompatible report formats")
    left, right = dict(metrics(before)), dict(metrics(after))
    changes = {}
    for name in sorted(left.keys() | right.keys()):
        a = left.get(name, {}).get("median")
        b = right.get(name, {}).get("median")
        changes[name] = dict(before_ms=a, after_ms=b,
                             change_percent=(b / a - 1) * 100 if a and b is not None else None)
    warnings = []
    for key in ("config", "user_id"):
        if before.get(key) != after.get(key):
            warnings.append(f"Different {key}")
    if before.get("service", {}).get("path") != after.get("service", {}).get("path"):
        warnings.append("Different recommendation paths")
    for field in ("commit", "dependencies", "cpu"):
        if before["environment"].get(field) != after["environment"].get(field):
            warnings.append(f"Different {field}")
    return {"catalog_sizes": [r["catalog"]["entertainment"] for r in (before, after)],
            "warnings": warnings, "medians": changes}


def summary(report):
    catalog = report["catalog"]
    print(f"Catalog {catalog['entertainment']}  Users {catalog['users']}  "
          f"Ratings {catalog['ratings']}  Logs {catalog['logs']}  User ID {report['user_id']}")
    print("Service", report["service"])
    print("Models", report["models"])
    print(f"{'Milliseconds':38} {'n':>5} {'median':>12} {'p95':>12} {'p99':>12}")
    for name, value in sorted(metrics(report)):
        if value["status"] != "measured":
            print(f"{name:38} {value['status']}  {value.get('reason', '')}")
            continue
        print(f"{name:38} {value['count']:5} {value['median']:12.4f}"
              f" {value['p95']:12.4f} {value['p99']:12.4f}{'*' if value['small_sample'] else ''}")
    print("* Fewer than 100 samples. Tail percentiles are descriptive only.")
    for scope, data in report["sql"].items():
        print(f"{scope} SQL median statements {data['statements']['median']}, "
              f"potential N+1 patterns {len(data['potential_n_plus_one'])}")
    for name in ("cache", "http"):
        print(name, report[name].get("status", "see metrics"))
