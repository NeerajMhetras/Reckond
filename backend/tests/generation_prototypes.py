"""Disposable SQL variants only. Never import these from an application or migration."""
from functools import lru_cache
from pathlib import Path
import runpy

from benchmark_generation_ingestion import BASE, TRACKED
from postgres_migrations import migration


SHARDS = (8, 16, 32, 64)
VARIANTS = ("base", "global", "deferred", *(f"shard{n}" for n in SHARDS))
SOURCES = ("catalog", "content", "ratings")

# Transition tables require ordinary AFTER triggers. Defer just the reductions
# via one queued row per distinct transaction/source, including cascade paths.
DEFER = """
CREATE TABLE experiment_pending (
    owner xid8, source varchar(32), PRIMARY KEY(owner,source)
);
CREATE FUNCTION experiment_flush() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE dirty text;
BEGIN
    FOR dirty IN SELECT source FROM experiment_pending
                 WHERE owner=NEW.owner ORDER BY source LOOP
        UPDATE recommendation_generations
        SET generation=generation+1, updated_at=clock_timestamp()
        WHERE name=dirty;
        IF NOT FOUND THEN RAISE EXCEPTION 'Missing source %', dirty; END IF;
    END LOOP;
    DELETE FROM experiment_pending WHERE owner=NEW.owner;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER experiment_flush AFTER INSERT ON experiment_pending
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION experiment_flush();
CREATE TRIGGER block_truncate BEFORE TRUNCATE ON experiment_pending
    FOR EACH STATEMENT EXECUTE FUNCTION rec_reject_truncate();
"""


def shard_sql(n):
    return f"""
ALTER TABLE recommendation_generations RENAME TO experiment_origin;
CREATE TABLE experiment_delta (
    name varchar(32) NOT NULL REFERENCES experiment_origin(name),
    shard integer NOT NULL CHECK (shard>=0 AND shard<{n}),
    delta bigint NOT NULL DEFAULT 0 CHECK(delta>=0),
    touched timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (name,shard)
);
INSERT INTO experiment_delta(name,shard)
    SELECT name,i FROM experiment_origin CROSS JOIN generate_series(0,{n-1}) i;
CREATE TRIGGER block_truncate BEFORE TRUNCATE ON experiment_delta
    FOR EACH STATEMENT EXECUTE FUNCTION rec_reject_truncate();
CREATE VIEW recommendation_generations AS
    SELECT b.name,(b.generation+sum(d.delta))::bigint AS generation,
           greatest(b.updated_at,max(d.touched)) AS updated_at
    FROM experiment_origin b JOIN experiment_delta d ON b.name=d.name
    GROUP BY b.name HAVING count(*)={n};
"""


@lru_cache(None)
def schema(variant):
    """Substitute only the rendered counter operations, retaining source classification."""
    if variant == "final":
        return migration("upgrade", "b642df19a702")
    if variant not in VARIANTS:
        raise ValueError(variant)
    sql = migration("upgrade", BASE if variant == "base" else TRACKED)
    if variant in ("base", "global"):
        return sql
    path = Path(__file__).resolve().parents[1] / "alembic/versions"
    bump = runpy.run_path(str(next(path.glob(f"{TRACKED}_*.py"))))["_bump"]
    n = None if variant == "deferred" else int(variant[5:])
    for source in SOURCES:
        original = bump(source)
        if original not in sql:
            raise RuntimeError("Counter SQL changed, review experiment")
        if n is None:
            replacement = f"""INSERT INTO experiment_pending VALUES(pg_current_xact_id(),'{source}')
                    ON CONFLICT DO NOTHING;"""
        else:
            replacement = f"""UPDATE experiment_delta SET delta=delta+1, touched=clock_timestamp()
                WHERE name='{source}' AND shard=(pg_current_xact_id()::text::bigint % {n});
                IF NOT FOUND THEN RAISE EXCEPTION 'Missing {source} shard'; END IF;"""
        sql = sql.replace(original, replacement)
    if "UPDATE recommendation_generations" in sql:
        raise RuntimeError("Unconverted trigger")
    return sql + "\n\n" + (DEFER if n is None else shard_sql(n)) + "\n\n"


SNAPSHOT = """SELECT (SELECT epoch FROM recommendation_tracking_epoch WHERE singleton),
    (SELECT generation FROM recommendation_generations WHERE name='catalog'),
    (SELECT generation FROM recommendation_generations WHERE name='content'),
    (SELECT generation FROM recommendation_generations WHERE name='ratings')"""

# Timing one query at a time within the backend avoids network and process launch.
READS = f"""DO $$
DECLARE t timestamptz; row_values record; samples double precision[] := '{{}}';
BEGIN
    FOR i IN 1..210 LOOP
        t := clock_timestamp();
        {SNAPSHOT} INTO row_values;
        IF i>10 THEN samples := array_append(samples,extract(epoch FROM clock_timestamp()-t)*1e6); END IF;
    END LOOP;
    RAISE LOG 'read_us %', array_to_string(samples,',');
END $$;"""
