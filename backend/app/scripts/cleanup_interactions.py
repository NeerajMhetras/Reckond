"""Remove expired passive observations only. Each bounded batch is a separate transaction."""
import argparse
from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import InteractionEvent as Event
from app.services.interaction_service import now


def cleanup(engine, batch_size=500, batches=10):
    if not (1 <= batch_size <= 2000 and 1 <= batches <= 100):
        raise ValueError("Expected 1..2000 rows per batch and 1..100 batches")
    total = 0
    for _ in range(batches):
        with Session(engine) as db, db.begin():
            if engine.dialect.name == "postgresql":
                db.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                db.execute(sa.text("SET LOCAL statement_timeout = '10s'"))
            cutoff = now(db) - timedelta(days=90)
            victims = (sa.select(Event.user_id, Event.event_id).where(Event.received_at < cutoff)
                       .order_by(Event.received_at, Event.user_id, Event.event_id)
                       .limit(batch_size).with_for_update(skip_locked=True).cte("victims"))
            stmt = sa.delete(Event.__table__).where(
                sa.tuple_(Event.user_id, Event.event_id).in_(sa.select(victims)))
            removed = len(db.execute(stmt.returning(Event.event_id)).all())
        total += removed
        if removed < batch_size:
            break
    return total


def main():
    from app.database.database import engine
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--batches", type=int, default=10)
    args = parser.parse_args()
    try:
        print("Expired observations deleted", cleanup(engine, args.batch_size, args.batches))
    except ValueError as exc:
        parser.error(str(exc))
    except SQLAlchemyError:
        parser.exit(1, "Observation cleanup failed. Check database connectivity and permissions.\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
