"""Inspect persistent recommendation state without opening a write transaction."""
import argparse
from dataclasses import asdict
import json

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database.database import SessionLocal
from app.recommendation.generations import InvalidGenerationState, global_snapshot
from app.services.ingestion_errors import database_failure


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-accounts", action="store_true",
                        help="Count missing, invalid or duplicate account revisions (maintenance scan)")
    args = parser.parse_args()
    try:
        with SessionLocal() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            result = asdict(global_snapshot(db))
            if args.verify_accounts:
                result["account_errors"] = db.scalar(text("""
                    SELECT count(*) FILTER (WHERE u.id IS NULL OR g.user_id IS NULL
                        OR g.account_revision IS NULL
                        OR g.account_revision = '00000000-0000-0000-0000-000000000000'
                        OR g.preference_generation IS NULL OR g.preference_generation < 1)
                        + count(g.account_revision) - count(DISTINCT g.account_revision)
                    FROM users u FULL JOIN recommendation_user_generations g ON u.id = g.user_id
                """))
            print(json.dumps(result, default=str, indent=2))
            if result.get("account_errors"):
                parser.exit(1, "Account tracking verification failed\n")
    except InvalidGenerationState as error:
        parser.error(str(error))
    except SQLAlchemyError as error:
        parser.error(database_failure(error)[0])


if __name__ == "__main__":
    main()
