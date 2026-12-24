"""Standalone SQL checks plus private multi-session lock diagnostics."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from time import monotonic

import psycopg2
import pytest

from benchmark_generation_prototypes import cluster, server
from generation_prototypes import SNAPSHOT, VARIANTS, schema
import test_generation_migrations as original


@pytest.mark.parametrize("variant", VARIANTS[2:])
def test_experimental_semantics(sql, variant):
    sql(schema(variant))
    sql(original.USERS + "\n\n" + original.TITLES)
    assert original.counts(sql) == (2, 2, 1)
    epoch = "SELECT epoch FROM recommendation_tracking_epoch"
    start = original.value(sql, epoch)
    original.test_stale_checkpoint_rolls_back_fixture_page(sql)
    original.test_cascades_and_account_reuse(sql)
    assert original.value(sql, epoch) == start
    sql("BEGIN; UPDATE entertainment SET title='cancelled'; ROLLBACK;")
    sql("INSERT INTO entertainment SELECT * FROM entertainment ON CONFLICT DO NOTHING;")
    sql("UPDATE entertainment SET title=title;")
    assert original.counts(sql) == (3, 3, 4)
    sql("UPDATE entertainment SET poster_url='new';")
    assert original.counts(sql) == (4, 3, 4)
    sql("UPDATE entertainment SET title='changed';")
    assert original.counts(sql) == (5, 4, 4)
    if variant == "deferred":
        assert original.value(sql, "SELECT count(*) FROM experiment_pending") == "0"
    else:
        sql("DELETE FROM experiment_delta WHERE name='catalog' AND shard=0;")
        assert original.value(sql, "SELECT count(*) FROM recommendation_generations") == "2"


@pytest.mark.parametrize("variant", ["deferred", "shard32"])
def test_interactions(sql, variant):
    sql(schema(variant))
    sql(original.USERS + "\n\n" + original.TITLES)
    original.test_bulk_ratings_and_logs(sql)


def row(db, query):
    with db.cursor() as cur:
        cur.execute(query)
        if cur.description:
            return cur.fetchone()


@pytest.mark.parametrize("variant", (*VARIANTS[2:], "final"))
def test_reverse_commit_visibility(variant):
    # Each blocking database call completes before the next one begins.
    with cluster(variant, 2) as data, server(data) as (dsn, _), \
            closing(psycopg2.connect(**dsn)) as a, closing(psycopg2.connect(**dsn)) as b, \
            closing(psycopg2.connect(**dsn)) as reader:
        reader.set_session(isolation_level="REPEATABLE READ", readonly=True)
        initial = row(reader, SNAPSHOT)[1]
        first = row(a, "SELECT pg_current_xact_id()")[0]
        row(a, "INSERT INTO entertainment(title,media_type) VALUES('A','MOVIE')")
        second = row(b, "SELECT pg_current_xact_id()")[0]
        if variant.startswith("shard"):
            assert (int(second)-int(first)) % int(variant[5:]) != 0
        row(b, "INSERT INTO entertainment(title,media_type) VALUES('B','MOVIE')")
        b.commit()
        assert row(reader, SNAPSHOT)[1] == initial
        reader.commit()
        assert row(reader, SNAPSHOT)[1] == initial+1
        assert row(reader, "SELECT title FROM entertainment") == ("B",)
        a.commit()
        assert row(reader, SNAPSHOT)[1] == initial+1
        reader.commit()
        assert row(reader, SNAPSHOT)[1] == initial+2
        assert row(reader, "SELECT count(*) FROM entertainment") == (2,)


@pytest.mark.parametrize("variant", ["global", "shard8"])
def test_counter_blocker(variant):
    with cluster(variant, 2) as data, server(data) as (dsn, _), \
            closing(psycopg2.connect(**dsn)) as a, closing(psycopg2.connect(**dsn)) as b, \
            closing(psycopg2.connect(**dsn)) as observer:
        observer.autocommit = True
        row(a, "INSERT INTO entertainment(title,media_type) VALUES('A','MOVIE')")
        table = "recommendation_generations"
        predicate = ""
        if variant == "shard8":
            # Force the same shard, even with unrelated XID allocation.
            shard = int(row(a, "SELECT pg_current_xact_id()")[0]) % 8
            for _ in range(64):
                if int(row(b, "SELECT pg_current_xact_id()")[0]) % 8 == shard:
                    break
                b.rollback()
            else:
                pytest.fail("Could not arrange same-shard collision")
            table = "experiment_delta"
            predicate = f" AND shard={shard}"
        for source in ("catalog", "content", "ratings"):
            query = f"SELECT 1 FROM {table} WHERE name='{source}'{predicate} FOR NO KEY UPDATE NOWAIT"
            row(b, "SAVEPOINT probe")
            if source == "ratings":
                assert row(b, query) == (1,)
            else:
                with pytest.raises(psycopg2.errors.LockNotAvailable):
                    row(b, query)
            row(b, "ROLLBACK TO probe")
            row(b, "RELEASE probe")
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(row, b, "INSERT INTO entertainment(title,media_type) VALUES('B','MOVIE')")
            deadline = monotonic()+5
            try:
                while monotonic() < deadline:
                    wait = row(observer, f"""SELECT locktype, mode, waitstart, pg_blocking_pids(pid)
                        FROM pg_locks WHERE pid={b.get_backend_pid()} AND NOT granted""")
                    if wait and a.get_backend_pid() in wait[3]:
                        print("confirmed blocker", wait)
                        break
                else:
                    pytest.fail("No blocking lock observed")
            finally:
                a.commit()
            pending.result(timeout=5)
            b.commit()
        assert row(observer, SNAPSHOT)[1:] == (6, 6, 1)


def test_deferred_lock_boundary(sql):
    sql(schema("deferred"))
    result = sql("""BEGIN;

INSERT INTO entertainment(id,title,media_type) VALUES (1,'A','MOVIE');

UPDATE entertainment SET title='B';

SELECT generation AS before_flush FROM recommendation_generations WHERE name='content';

SET CONSTRAINTS ALL IMMEDIATE;

SELECT generation AS after_flush FROM recommendation_generations WHERE name='content';

ROLLBACK;""")
    assert 'before_flush = "1"' in result and 'after_flush = "2"' in result
    assert original.counts(sql) == (1, 1, 1)


@pytest.mark.parametrize("variant", ["shard8", "shard64"])
def test_transaction_uses_one_shard(sql, variant):
    sql(schema(variant))
    sql("""BEGIN;
        INSERT INTO entertainment(id,title,media_type) VALUES (1,'A','MOVIE');
        SAVEPOINT nested;
        UPDATE entertainment SET title='rolled back';
        ROLLBACK TO nested;
        UPDATE entertainment SET title='B';
        COMMIT;""")
    assert original.counts(sql) == (3, 3, 1)
    assert original.value(sql, "SELECT count(DISTINCT shard) FROM experiment_delta WHERE delta>0") == "1"
