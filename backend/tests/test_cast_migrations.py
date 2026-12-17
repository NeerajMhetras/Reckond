"""Exercise Alembic's rendered SQL in disposable, socket-free PostgreSQL clusters."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


BASE = "e17c1c0a9ea6"
MOVIE = "71c9276fb4be"
SERIES = "33dbde472556"


def migration(direction, revisions):
    return subprocess.check_output(
        [sys.executable, "-m", "alembic", direction, revisions, "--sql"],
        cwd=Path(__file__).resolve().parents[1], text=True,
        env=dict(os.environ, DATABASE_URL="postgresql+psycopg2://tester@/postgres"),
    )


@pytest.fixture
def sql(tmp_path):
    if os.geteuid() == 0 or not all(shutil.which(c) for c in ("initdb", "postgres")):
        pytest.skip("Requires PostgreSQL server binaries and a non-root user")
    data = tmp_path / "data"
    subprocess.run(["initdb", "-D", data, "--no-locale", "-E", "UTF8", "-A", "trust"],
                   check=True)

    def execute(statement, *, rejected_by=None):
        # Single-user mode accepts blank-line-delimited commands with -j.
        output = subprocess.check_output(
            ["postgres", "--single", "-j", "-D", data, "-c", "log_error_verbosity=verbose",
             "postgres"], input=statement + "\n\n", stderr=subprocess.STDOUT, text=True,
        )
        if rejected_by:
            assert "23514" in output and rejected_by in output, output
        else:
            assert "ERROR:" not in output, output
        return output

    return execute


def check_schema(sql, revision):
    movie = "character varying(255)" if revision == BASE else "text"
    series = "text" if revision == SERIES else "character varying(255)"
    result = sql(f"""
        SELECT version_num = '{revision}' AND (
            SELECT count(*) FROM pg_attribute
            WHERE attname = 'character' AND NOT attnotnull
              AND (attrelid, format_type(atttypid, atttypmod)) IN (
                  ('movie_cast'::regclass, '{movie}'), ('series_cast'::regclass, '{series}')
              )
        ) = 2 AS correct FROM alembic_version;
    """)
    assert 'correct = "t"' in result, result


def test_fresh_upgrade_and_compatible_downgrades(sql):
    sql(migration("upgrade", "head"))
    check_schema(sql, SERIES)
    sql(migration("downgrade", f"{SERIES}:{MOVIE}"))
    check_schema(sql, MOVIE)
    sql(migration("downgrade", f"{MOVIE}:{BASE}"))
    check_schema(sql, BASE)


@pytest.mark.parametrize("role", ["repeat('界', 300)", "repeat('x', 255) || ' '"])
def test_existing_movie_revision_and_lossless_guards(sql, role):
    sql(migration("upgrade", MOVIE))
    check_schema(sql, MOVIE)
    sql(f"""INSERT INTO entertainment(id,title,media_type) VALUES
            (1,'Movie','MOVIE'), (2,'Series','SERIES');

INSERT INTO people(id,external_id,name) VALUES (1,42,'Actor');

INSERT INTO movie_details(id,entertainment_id) VALUES (1,1);

INSERT INTO series_details(id,entertainment_id,series_type) VALUES (1,2,'TV');

INSERT INTO movie_cast(movie_id,person_id,character) VALUES (1,1,{role});

INSERT INTO series_cast(series_id,person_id,character) VALUES (1,1,'Existing');""")
    sql(migration("downgrade", f"{MOVIE}:{BASE}"), rejected_by="ck_movie_cast_character_fits")
    check_schema(sql, MOVIE)
    sql(migration("upgrade", f"{MOVIE}:{SERIES}"))
    check_schema(sql, SERIES)
    sql(f"INSERT INTO series_cast(series_id,person_id,character) VALUES (1,1,{role});")
    sql(migration("downgrade", f"{SERIES}:{MOVIE}"), rejected_by="ck_series_cast_character_fits")
    check_schema(sql, SERIES)
    result = sql(f"""SELECT (SELECT character FROM movie_cast) = {role}
        AND (SELECT array_agg(character ORDER BY id) FROM series_cast)
            = ARRAY['Existing', {role}] AS intact;""")
    assert 'intact = "t"' in result, result
