"""Exercise the triggers using real PostgreSQL even without a listening socket."""
import re

import pytest

from postgres_migrations import migration


PARENT = "33dbde472556"
TRACKED = "ece1d237e01d"
HEAD = "b642df19a702"
USERS = "INSERT INTO users VALUES (1,'u','u','x'),(2,'v','v','x');"
TITLES = """INSERT INTO entertainment(id,title,media_type,external_source,external_id) VALUES
(1,'Film','MOVIE','TMDB','1'), (2,'Show','SERIES','TMDB','2'),
(3,'Novel','BOOK','GOOGLE_BOOKS','3'), (4,'Game','GAME','IGDB','4');"""
RATINGS = """INSERT INTO ratings(user_id,entertainment_id,rating,created_at,updated_at)
SELECT u.id,e.id,8,now(),now() FROM users u CROSS JOIN entertainment e;"""
LOG = "INSERT INTO entertainment_logs VALUES (1,1,1,'WATCHED',now(),now(),now());"


def value(sql, expression):
    result = sql(f"SELECT ({expression}) AS observed;")
    match = re.search(r'observed = "([^"]+)"', result)
    assert match, result
    return match[1]


def counts(sql):
    return tuple(map(int, value(sql, """
        SELECT string_agg(generation::text, ',' ORDER BY name)
        FROM recommendation_generations
    """).split(",")))


def preferences(sql):
    return value(sql, """SELECT string_agg(preference_generation::text, ',' ORDER BY user_id)
                         FROM recommendation_user_generations""")


@pytest.fixture
def tracked(sql):
    sql(migration("upgrade", HEAD))
    sql(USERS + "\n\n" + TITLES)
    assert counts(sql) == (2, 2, 1)
    assert preferences(sql) == "1,1"
    return sql


def test_install_existing_accounts_reinstall_and_epoch(sql):
    sql(migration("upgrade", PARENT))
    sql(USERS + "\n\n" + TITLES + "\n\n" + RATINGS)
    upgrade = migration("upgrade", f"{PARENT}:{HEAD}")
    sql(upgrade)
    epoch = "SELECT epoch FROM recommendation_tracking_epoch"
    first = value(sql, epoch)
    assert counts(sql) == (1, 1, 1)
    assert preferences(sql) == "1,1"
    sql(migration("downgrade", f"{HEAD}:{PARENT}"))
    assert value(sql, "to_regclass('recommendation_generations') IS NULL") == "t"
    sql("UPDATE ratings SET rating=9;")
    sql(upgrade)
    assert value(sql, epoch) != first
    assert preferences(sql) == "1,1"
    assert value(sql, "SELECT count(*) FROM ratings WHERE rating=9") == "8"


def test_projection_and_display_fields(tracked):
    sql = tracked
    both = [
        "INSERT INTO movie_details VALUES (1,1)",
        "INSERT INTO series_details VALUES (2,2,'TV')",
        "INSERT INTO book_details VALUES (3,3)",
        "INSERT INTO game_details VALUES (4,4)",
        "INSERT INTO genres VALUES(1,1,'Drama')",
        "INSERT INTO keywords VALUES(1,1,'Star')",
        "INSERT INTO people VALUES(1,1,'Actor'),(2,2,'Director')",
        "INSERT INTO authors VALUES(1,'Writer')",
        "INSERT INTO platforms VALUES(1,'PC')",
        "INSERT INTO book_authors VALUES(3,1)",
        "INSERT INTO game_platforms VALUES(4,1)",
        "UPDATE book_details SET publisher='Publisher'",
        "UPDATE series_details SET series_type='ANIMATED'",
        "UPDATE entertainment SET title=title || '!',description='Story'",
    ]
    display = [
        "UPDATE entertainment SET poster_url='poster'",
        "UPDATE entertainment SET backdrop_url='background'",
        "UPDATE movie_details SET runtime=120",
        "UPDATE series_details SET number_of_seasons=3",
        "UPDATE book_details SET pages=300",
    ]
    for kind, key in (("movie", 1), ("series", 2)):
        both.extend([
            f"INSERT INTO {kind}_genres VALUES({key},1)",
            f"INSERT INTO {kind}_keywords VALUES({key},1)",
            f"INSERT INTO {kind}_cast VALUES(1,{key},1)",
            f"INSERT INTO {kind}_crew VALUES(1,{key},2)",
        ])
        display.extend([
            f"UPDATE {kind}_cast SET character=repeat('界',300)",
            f"UPDATE {kind}_cast SET cast_order=4",
            f"UPDATE {kind}_crew SET department='Music',job='Composer'",
        ])
    both.extend(["UPDATE people SET name=name || '!'",
                 "UPDATE movie_cast SET person_id=2", "DELETE FROM series_genres"])
    for group, content in ((both, 1), (display, 0)):
        for statement in group:
            c, f, r = counts(sql)
            sql(statement + ";")
            assert counts(sql) == (c + 1, f + content, r), statement

    before = counts(sql)
    sql("""UPDATE movie_cast SET character=character;
        UPDATE book_authors SET author_id=author_id;
        UPDATE people SET external_id=external_id+100;
        UPDATE entertainment SET title=title, description=description;
        DELETE FROM entertainment WHERE false;
        INSERT INTO movie_genres VALUES(1,1) ON CONFLICT DO NOTHING;
        INSERT INTO entertainment(title,media_type,external_source,external_id)
        VALUES ('Film','MOVIE','TMDB','1') ON CONFLICT DO NOTHING;
        INSERT INTO reviews VALUES(1,1,1,'Hi',now(),now());
        INSERT INTO watchlists VALUES(1,1,1,now());""")
    assert counts(sql) == before and preferences(sql) == "1,1"


def test_bulk_ratings_and_logs(tracked):
    sql = tracked
    sql(RATINGS)
    assert counts(sql) == (2, 2, 2) and preferences(sql) == "2,2"
    sql("UPDATE ratings SET rating=CASE WHEN user_id=1 THEN 7 ELSE rating END;")
    assert preferences(sql) == "3,2"
    sql("UPDATE ratings SET rating=rating,updated_at=now();")
    sql(RATINGS[:-1] + " ON CONFLICT DO NOTHING;")
    assert counts(sql) == (2, 2, 3) and preferences(sql) == "3,2"
    sql("DELETE FROM ratings;")
    assert counts(sql) == (2, 2, 4) and preferences(sql) == "4,3"
    sql(LOG)
    assert preferences(sql) == "5,3"
    sql("UPDATE entertainment_logs SET action='WATCHED';")
    assert preferences(sql) == "5,3"
    sql("UPDATE entertainment_logs SET action='COMPLETED';")
    assert preferences(sql) == "6,3"
    sql("UPDATE entertainment_logs SET user_id=2;")
    assert preferences(sql) == "7,4"
    sql("DELETE FROM entertainment_logs;")
    assert preferences(sql) == "7,5" and counts(sql) == (2, 2, 4)


def test_cascades_and_account_reuse(tracked):
    sql = tracked
    revision = "SELECT account_revision FROM recommendation_user_generations WHERE user_id=1"
    previous = value(sql, revision)
    sql(RATINGS)
    sql(LOG)
    sql("DELETE FROM entertainment WHERE id=1;")
    assert counts(sql) == (3, 3, 3) and preferences(sql) == "5,3"
    sql(LOG.replace("1,1,1", "1,1,2"))
    sql("DELETE FROM users WHERE id=1;")
    assert preferences(sql) == "3" and counts(sql) == (3, 3, 4)
    sql("INSERT INTO users VALUES (1,'other','other','x');")
    assert preferences(sql) == "1,3" and value(sql, revision) != previous


def test_rollback_missing_state_and_truncate(tracked):
    sql = tracked
    sql(f"BEGIN; {RATINGS} {LOG} UPDATE entertainment SET title='lost'; ROLLBACK;")
    assert counts(sql) == (2, 2, 1) and preferences(sql) == "1,1"
    for table in ("users", "entertainment", "ratings", "recommendation_generations"):
        sql(f"TRUNCATE {table} CASCADE;", rejected_by="TRUNCATE blocked", sqlstate="P0001")
    sql("DELETE FROM recommendation_user_generations WHERE user_id=1;")
    sql(RATINGS, rejected_by="Missing recommendation preference", sqlstate="P0001")
    assert counts(sql) == (2, 2, 1)
    assert value(sql, "SELECT count(*) FROM ratings") == "0"
    sql("DELETE FROM recommendation_generations WHERE name='content';")
    sql("UPDATE entertainment SET title='lost';", rejected_by="Missing recommendation generation",
        sqlstate="P0001")
    assert value(sql, "SELECT generation FROM recommendation_generations WHERE name='catalog'") == "2"
    assert value(sql, "SELECT title FROM entertainment WHERE id=1") == "Film"


def test_stale_checkpoint_rolls_back_fixture_page(tracked):
    # SQL-level equivalent of the worker's rejected conditional UPDATE.
    # The separate multi-session test exercises the actual worker.
    sql = tracked
    sql("""INSERT INTO ingestion_jobs(id,provider,job_type,media_type,status,worker_id,version)
           VALUES(1,'TMDB','discover','MOVIE','running','new',2);""")
    sql("""BEGIN;
        INSERT INTO entertainment(id,title,media_type) VALUES(5,'Late','MOVIE');
        INSERT INTO movie_details(id,entertainment_id) VALUES(5,5);
        DO $$
        BEGIN
            UPDATE ingestion_jobs SET items_imported=1, cursor='{"page":2}'
             WHERE id=1 AND worker_id='old' AND version=1;
            IF NOT FOUND THEN RAISE EXCEPTION 'Lost ownership'; END IF;
        END $$;
        COMMIT;""", rejected_by="Lost ownership", sqlstate="P0001")
    assert counts(sql) == (2, 2, 1)
    assert value(sql, "SELECT count(*) FROM entertainment") == "4"
    assert value(sql, "SELECT items_imported=0 AND cursor='{}' AND version=2 FROM ingestion_jobs") == "t"


def empty_queue(sql):
    assert value(sql, "SELECT count(*) FROM recommendation_pending") == "0"


def test_successor_round_trip(sql):
    sql(migration("upgrade", TRACKED))
    sql("\n\n".join((USERS, TITLES, RATINGS)))

    def identity():
        return value(sql, """SELECT epoch::text || string_agg(account_revision::text, ',' ORDER BY user_id)
            FROM recommendation_tracking_epoch CROSS JOIN recommendation_user_generations
            GROUP BY epoch"""), preferences(sql)

    before = identity()
    assert counts(sql) == (2, 2, 2)
    update = "BEGIN; UPDATE entertainment SET title='A'; UPDATE entertainment SET title='B'; COMMIT;"
    upgrade = migration("upgrade", f"{TRACKED}:{HEAD}")
    sql("CREATE ROLE importer; ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO importer;")
    sql(upgrade)
    assert value(sql, "has_table_privilege('importer','recommendation_pending','DELETE')") == "f"
    assert identity() == before and counts(sql) == (2, 2, 2)
    sql(update)
    empty_queue(sql)
    assert counts(sql) == (3, 3, 2)
    sql(migration("downgrade", f"{HEAD}:{TRACKED}"))
    assert value(sql, "to_regclass('recommendation_pending') IS NULL") == "t"
    assert identity() == before and counts(sql) == (3, 3, 2)
    sql(update)
    sql(upgrade)
    assert identity() == before and counts(sql) == (5, 5, 2)


def test_mixed_savepoints_and_flush(tracked):
    sql = tracked
    output = sql(f"""BEGIN;

UPDATE entertainment SET poster_url='x';

SAVEPOINT partial;

UPDATE entertainment SET title='discard';

{RATINGS}

ROLLBACK TO partial;

SELECT count(*) AS retained FROM recommendation_pending;

SELECT generation AS prior FROM recommendation_generations WHERE name='catalog';

COMMIT;""")
    assert 'retained = "1"' in output and 'prior = "2"' in output
    assert counts(sql) == (3, 2, 1) and preferences(sql) == "1,1"
    empty_queue(sql)
    mixed = f"""{RATINGS}
        UPDATE ratings SET rating=9;
        {LOG}
        UPDATE entertainment SET title='a';
        UPDATE entertainment SET title='b';"""
    sql(f"BEGIN; {mixed} SET CONSTRAINTS ALL IMMEDIATE; ROLLBACK;")
    assert counts(sql) == (3, 2, 1) and preferences(sql) == "1,1"
    empty_queue(sql)
    sql(f"BEGIN; {mixed} COMMIT;")
    assert counts(sql) == (4, 3, 2) and preferences(sql) == "4,3"
    empty_queue(sql)
    sql("""BEGIN; UPDATE entertainment SET title='c';
        SET CONSTRAINTS rec_flush IMMEDIATE;
        UPDATE entertainment SET title='d';
        SET CONSTRAINTS ALL DEFERRED;
        UPDATE entertainment SET title='e';
        UPDATE entertainment SET title='f'; COMMIT;""")
    assert counts(sql) == (7, 6, 2)
    empty_queue(sql)


def test_marker_privileges_and_failure(tracked):
    sql = tracked
    sql("CREATE ROLE writer; GRANT SELECT, UPDATE ON entertainment TO writer;")
    sql("SET ROLE writer; UPDATE entertainment SET title='allowed';")
    assert counts(sql) == (3, 3, 1)
    for attempt in ("DELETE FROM recommendation_pending",
                    "INSERT INTO recommendation_pending VALUES(pg_current_xact_id(),'ratings')"):
        sql(f"SET ROLE writer; {attempt};", rejected_by="permission denied", sqlstate="42501")
    sql("TRUNCATE recommendation_pending;", rejected_by="TRUNCATE blocked", sqlstate="P0001")
    sql("DELETE FROM recommendation_generations WHERE name='content';")
    sql("BEGIN; UPDATE entertainment SET title='lost'; COMMIT;",
        rejected_by="Missing recommendation generation", sqlstate="P0001")
    assert value(sql, "SELECT title FROM entertainment WHERE id=1") == "allowed"
    empty_queue(sql)


def test_savepoint_restores_drained_markers_and_connection_reuse(tracked):
    sql = tracked
    output = sql("""BEGIN;

UPDATE entertainment SET title='kept';

SAVEPOINT early;

SET CONSTRAINTS ALL IMMEDIATE;

SELECT count(*) AS drained FROM recommendation_pending;

ROLLBACK TO early;

SELECT count(*) AS restored FROM recommendation_pending;

UPDATE entertainment SET title='also kept';

COMMIT;

BEGIN;

UPDATE entertainment SET title='discarded';

ROLLBACK;

BEGIN;

UPDATE entertainment SET poster_url='new';

COMMIT;

SELECT count(*) AS remaining FROM recommendation_pending;""")
    assert 'drained = "0"' in output and 'restored = "2"' in output
    assert 'remaining = "0"' in output
    assert counts(sql) == (4, 3, 1)
    assert value(sql, "SELECT title FROM entertainment WHERE id=1") == "also kept"


def test_bounded_mixed_commits(sql):
    """Single-backend correctness check, including a rejected expired page."""
    from benchmark_generation_ingestion import page, seed

    sql(migration("upgrade", HEAD))
    sql("\n\n".join((seed(1), USERS, """
        UPDATE ingestion_jobs SET lease_expires_at=clock_timestamp()+interval '90 seconds';
        CREATE TABLE identities AS SELECT epoch, user_id, account_revision
        FROM recommendation_tracking_epoch CROSS JOIN recommendation_user_generations;""")))
    commands = []
    for i in range(100):
        mutation = ("""INSERT INTO ratings(user_id,entertainment_id,rating,created_at,updated_at)
                     VALUES(1,10000000,8,now(),now());""" if i % 3 == 0 else
                    "UPDATE ratings SET rating=9;" if i % 3 == 1 else "DELETE FROM ratings;")
        commands.extend(["BEGIN;", mutation if i % 3 else "", page(1, i, 5),
                         mutation if not i % 3 else "", "COMMIT;", f"""
            SELECT (NOT EXISTS (SELECT FROM recommendation_pending)
                AND (SELECT array_agg(generation ORDER BY name) FROM recommendation_generations)
                    = ARRAY[{i+3},{i+3},{i+2}]::bigint[]
                AND (SELECT preference_generation={i+2} FROM recommendation_user_generations WHERE user_id=1)
                AND (SELECT version={i+1} AND items_imported={20*(i+1)}
                    AND lease_expires_at>clock_timestamp() FROM ingestion_jobs WHERE id=1)
                AND (SELECT count(*)=2 FROM identities JOIN recommendation_tracking_epoch USING(epoch)
                    JOIN recommendation_user_generations USING(user_id,account_revision))) AS consistent;"""])
    output = sql("\n\n".join(filter(None, commands)))
    assert output.count('consistent = "t"') == 100
    sql("UPDATE ingestion_jobs SET lease_expires_at=clock_timestamp()-interval '1 second';")
    sql(f"""BEGIN;
        DO $$ BEGIN
            {page(1, 100, 5)}
            IF NOT FOUND THEN RAISE EXCEPTION 'Expired lease'; END IF;
        END $$; COMMIT;""", rejected_by="Expired lease", sqlstate="P0001")
    assert counts(sql) == (102, 102, 101)
    assert preferences(sql) == "101,1"
    assert value(sql, "SELECT count(*) FROM entertainment") == "2000"
    assert value(sql, "SELECT version FROM ingestion_jobs") == "100"
    empty_queue(sql)
