"""Read one private worker sample. Never initialize models in this CLI."""
import argparse
import json

from app.core.config import settings
from app.recommendation.diagnostics import private_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int)
    args = parser.parse_args()
    if settings.RECOMMENDATION_STATUS_DIR is None:
        parser.error("Worker snapshots are disabled")
    try:
        data = json.loads(private_path(settings.RECOMMENDATION_STATUS_DIR, args.pid).read_text())
        if data["pid"] != args.pid:
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError):
        parser.error("No readable private sample for this PID")
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
