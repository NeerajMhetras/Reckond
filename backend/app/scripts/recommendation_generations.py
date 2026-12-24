"""Inspect persistent recommendation state without opening a write transaction."""
import argparse
from dataclasses import asdict
import json

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database.database import SessionLocal
from app.recommendation.generations import InvalidGenerationState, combined_snapshot, global_snapshot
from app.services.ingestion_errors import database_failure


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, help="Include this account's preference state")
    args = parser.parse_args()
    try:
        with SessionLocal() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            result = (global_snapshot(db) if args.user_id is None
                      else combined_snapshot(db, args.user_id))
            print(json.dumps(asdict(result), default=str, indent=2))
    except InvalidGenerationState as error:
        parser.error(str(error))
    except SQLAlchemyError as error:
        parser.error(database_failure(error)[0])


if __name__ == "__main__":
    main()
