"""Defer global recommendation increments until transaction end."""
from alembic import op


revision = "b642df19a702"
down_revision = "ece1d237e01d"
branch_labels = None
depends_on = None

# Frozen projections for this revision. The first group changes features, the
# second changes only response data. Include identity to detect reassignment.
MEDIA = {
    "entertainment": ("id,title,description",
                      "poster_url,backdrop_url,release_date,media_type,language,external_id,external_source"),
    "movie_details": ("id,entertainment_id", "runtime,budget,revenue"),
    "series_details": ("id,entertainment_id,series_type,animation_type", "number_of_seasons,number_of_episodes"),
    "book_details": ("id,entertainment_id,publisher", "isbn,pages"),
    "game_details": ("id,entertainment_id", ""),
    "movie_cast": ("id,movie_id,person_id", "character,cast_order"),
    "series_cast": ("id,series_id,person_id", "character,cast_order"),
    "movie_crew": ("id,movie_id,person_id", "department,job"),
    "series_crew": ("id,series_id,person_id", "department,job"),
    "movie_genres": ("movie_id,genre_id", ""),
    "movie_keywords": ("movie_id,keyword_id", ""),
    "series_genres": ("series_id,genre_id", ""),
    "series_keywords": ("series_id,keyword_id", ""),
    "book_authors": ("book_id,author_id", ""),
    "game_platforms": ("game_id,platform_id", ""),
    **{name: ("id,name", "") for name in ("genres", "keywords", "people", "authors", "platforms")},
}


def _prepare():
    op.execute(f"LOCK TABLE {', '.join(MEDIA)}, ratings IN SHARE ROW EXCLUSIVE MODE")
    # Capture the trusted installation schema, never the caller's temp schema.
    op.execute("""DO $$
    BEGIN
        PERFORM set_config('search_path', format('%I, pg_temp', current_schema()), true);
    END $$""")


def _pending():
    op.execute("""CREATE TABLE recommendation_pending (
        owner xid8 NOT NULL CHECK (owner = pg_current_xact_id()),
        source varchar(32) NOT NULL CHECK (source IN ('catalog','content','ratings')),
        PRIMARY KEY (owner, source)
    ) WITH (autovacuum_vacuum_threshold=50, autovacuum_vacuum_scale_factor=0.01)""")
    op.execute("REVOKE ALL ON recommendation_pending FROM PUBLIC")
    # ALTER DEFAULT PRIVILEGES may have granted access directly to writer roles.
    op.execute("""DO $$
    DECLARE grantee_name text;
    BEGIN
        FOR grantee_name IN
            SELECT DISTINCT r.rolname FROM pg_class c
            CROSS JOIN LATERAL aclexplode(c.relacl) a
            JOIN pg_roles r ON r.oid=a.grantee
            WHERE c.oid='recommendation_pending'::regclass AND a.grantee<>c.relowner
        LOOP
            EXECUTE format('REVOKE ALL ON recommendation_pending FROM %I', grantee_name);
        END LOOP;
    END $$""")
    op.execute("""CREATE FUNCTION rec_flush() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
        DECLARE dirty text;
        BEGIN
            IF NEW.owner <> pg_current_xact_id() THEN
                RAISE EXCEPTION 'Foreign recommendation marker';
            END IF;
            -- The first event drains this transaction. Later events see no rows.
            FOR dirty IN
                WITH drained AS (
                    DELETE FROM recommendation_pending WHERE owner=NEW.owner RETURNING source
                )
                SELECT source FROM drained ORDER BY source COLLATE "C"
            LOOP
                UPDATE recommendation_generations
                   SET generation=generation+1, updated_at=clock_timestamp()
                 WHERE name=dirty;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Missing recommendation generation %', dirty;
                END IF;
            END LOOP;
            RETURN NULL;
        END $$""")
    op.execute("""CREATE CONSTRAINT TRIGGER rec_flush AFTER INSERT ON recommendation_pending
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION rec_flush()""")
    op.execute("REVOKE EXECUTE ON FUNCTION rec_flush() FROM PUBLIC")
    op.execute("""CREATE TRIGGER rec_no_truncate BEFORE TRUNCATE ON recommendation_pending
        FOR EACH STATEMENT EXECUTE FUNCTION rec_reject_truncate()""")


def _install(deferred):
    # Keep existing trigger OIDs, transition relations and projection semantics.
    def function(name, body, declarations=""):
        security = "DEFINER" if deferred else "INVOKER"
        op.execute(f"""CREATE OR REPLACE FUNCTION rec_{name}() RETURNS trigger
            LANGUAGE plpgsql SECURITY {security} SET search_path FROM CURRENT AS $rec$
            {declarations}
            BEGIN
                {body}
                RETURN NULL;
            END;
            $rec$""")
        if deferred:
            op.execute(f"REVOKE EXECUTE ON FUNCTION rec_{name}() FROM PUBLIC")

    def bump(*sources):
        if deferred:
            values = ",".join(f"(pg_current_xact_id(),'{source}')" for source in sources)
            return f"""INSERT INTO recommendation_pending VALUES {values}
                       ON CONFLICT (owner,source) DO NOTHING;"""
        return " ".join(immediate(source) for source in sources)

    def immediate(source):
        return f"""UPDATE recommendation_generations
                      SET generation=generation+1, updated_at=clock_timestamp()
                    WHERE name='{source}';
                   IF NOT FOUND THEN
                       RAISE EXCEPTION 'Missing recommendation generation {source}';
                   END IF;"""

    both = bump("catalog", "content")
    function("media", f"""
        PERFORM FROM changed LIMIT 1;
        IF FOUND THEN {both} END IF;""")
    for table, (features, display) in MEDIA.items():
        fallback = ""
        if display:
            fallback = f"""ELSIF EXISTS (SELECT id,{display} FROM changed
                                         EXCEPT ALL SELECT id,{display} FROM previous)
                           THEN {bump('catalog')}"""
        function(f"update_{table}", f"""
            IF EXISTS (SELECT {features} FROM changed EXCEPT ALL SELECT {features} FROM previous)
            THEN {both}
            {fallback}
            END IF;""")

    fields = "id,user_id,entertainment_id,rating"
    function("change_ratings", f"""
        IF TG_OP = 'UPDATE' THEN
            SELECT ARRAY(
                SELECT DISTINCT user_id FROM (
                    (SELECT {fields} FROM changed EXCEPT ALL SELECT {fields} FROM previous)
                    UNION ALL
                    (SELECT {fields} FROM previous EXCEPT ALL SELECT {fields} FROM changed)
                ) delta ORDER BY user_id
            ) INTO affected;
        ELSE
            SELECT ARRAY(SELECT DISTINCT user_id FROM changed ORDER BY user_id) INTO affected;
        END IF;
        IF cardinality(affected) > 0 THEN
            {bump('ratings')}
            PERFORM rec_preferences(affected);
        END IF;""", declarations="DECLARE affected integer[];")


def upgrade():
    _prepare()
    _pending()
    op.execute("ALTER FUNCTION rec_preferences(integer[]) SET search_path FROM CURRENT")
    _install(True)


def downgrade():
    _prepare()
    op.execute("LOCK TABLE recommendation_pending IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$
    BEGIN
        IF EXISTS (SELECT FROM recommendation_pending) THEN
            RAISE EXCEPTION 'Pending recommendation changes';
        END IF;
    END $$""")
    _install(False)
    op.execute("DROP TABLE recommendation_pending")
    op.execute("DROP FUNCTION rec_flush()")
