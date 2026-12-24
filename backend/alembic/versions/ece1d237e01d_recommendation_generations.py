"""Track recommendation inputs in the transaction that changes them."""
from alembic import op
import sqlalchemy as sa


revision = "ece1d237e01d"
down_revision = "33dbde472556"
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
INTERACTIONS = {
    "ratings": "id,user_id,entertainment_id,rating",
    "entertainment_logs": "id,user_id,entertainment_id,action,logged_at",
}
STATE = ("recommendation_generations", "recommendation_user_generations", "recommendation_tracking_epoch")
SOURCES = (*MEDIA, *INTERACTIONS, "users")


def _tables():
    op.create_table(
        STATE[0],
        sa.Column("name", sa.String(32), primary_key=True),
        sa.Column("generation", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("generation >= 0", name="ck_rec_generation"),
        sa.CheckConstraint("name IN ('catalog', 'content', 'ratings')", name="ck_rec_source"),
    )
    op.create_table(
        STATE[1],
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("preference_generation", sa.BigInteger, nullable=False, server_default="1"),
        sa.Column("account_revision", sa.UUID, nullable=False, server_default=sa.func.gen_random_uuid()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("preference_generation >= 0", name="ck_rec_preference"),
    )
    op.create_table(
        STATE[2],
        sa.Column("singleton", sa.Boolean, primary_key=True, server_default=sa.true()),
        sa.Column("epoch", sa.UUID, nullable=False, server_default=sa.func.gen_random_uuid()),
        sa.CheckConstraint("singleton", name="ck_rec_singleton"),
    )
    op.execute("INSERT INTO recommendation_tracking_epoch DEFAULT VALUES")
    op.execute("INSERT INTO recommendation_generations(name,generation) VALUES "
               "('catalog',1),('content',1),('ratings',1)")


def _function(name, body, args="", returns="trigger", declarations=""):
    # Keep the migration's schema search path even for maintenance clients.
    op.execute(f"""CREATE FUNCTION rec_{name}({args}) RETURNS {returns}
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $rec$
        {declarations}
        BEGIN
            {body}
        END;
        $rec$""")


def _trigger(table, event, function):
    transition = {
        "INSERT": "NEW TABLE AS changed",
        "DELETE": "OLD TABLE AS changed",
        "UPDATE": "OLD TABLE AS previous NEW TABLE AS changed",
    }[event]
    op.execute(f"""CREATE TRIGGER rec_{event.lower()} AFTER {event} ON {table}
        REFERENCING {transition} FOR EACH STATEMENT EXECUTE FUNCTION rec_{function}()""")


def _bump(source):
    # Emit constant SQL inline to avoid nested function calls on every bulk insert.
    return f"""UPDATE recommendation_generations
          SET generation = generation + 1, updated_at = clock_timestamp()
        WHERE name = '{source}';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Missing recommendation generation {source}';
        END IF;"""


def _media_update(table, features, display):
    # UPDATE has equal-sized transition sets. EXCEPT ALL compares NULLs as
    # equal and retains multiplicity, including on composite-key link tables.
    check_display = ""
    if display:
        check_display = f"""
            ELSIF EXISTS (SELECT id,{display} FROM changed EXCEPT ALL SELECT id,{display} FROM previous)
            THEN {_bump('catalog')}"""
    _function(f"update_{table}", f"""
        IF EXISTS (SELECT {features} FROM changed EXCEPT ALL SELECT {features} FROM previous) THEN
            {_bump('catalog')}
            {_bump('content')}{check_display}
        END IF;
        RETURN NULL;""")
    _trigger(table, "UPDATE", f"update_{table}")


def _interactions(table, fields):
    bump = _bump("ratings") if table == "ratings" else ""
    _function(f"change_{table}", f"""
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
            {bump}
            PERFORM rec_preferences(affected);
        END IF;
        RETURN NULL;""", declarations="DECLARE affected integer[];")
    for event in ("INSERT", "UPDATE", "DELETE"):
        _trigger(table, event, f"change_{table}")


def upgrade():
    # Prevent a gap between initialization and trigger installation.
    op.execute(f"LOCK TABLE {', '.join(SOURCES)} IN SHARE ROW EXCLUSIVE MODE")
    _tables()
    op.execute("INSERT INTO recommendation_user_generations(user_id) SELECT id FROM users")
    _function("preferences", """
        -- A cascading user delete has no surviving parent. Never upsert here.
        WITH targets AS MATERIALIZED (
            SELECT g.user_id FROM recommendation_user_generations g
            JOIN users u ON u.id = g.user_id
            WHERE g.user_id = ANY(affected)
            ORDER BY g.user_id FOR NO KEY UPDATE OF g
        )
        UPDATE recommendation_user_generations g
           SET preference_generation = g.preference_generation + 1, updated_at = clock_timestamp()
          FROM targets t WHERE g.user_id = t.user_id;
        GET DIAGNOSTICS advanced = ROW_COUNT;
        IF advanced <> (SELECT count(*) FROM users WHERE id = ANY(affected)) THEN
            RAISE EXCEPTION 'Missing recommendation preference state';
        END IF;""", "affected integer[]", "void", "DECLARE advanced bigint;")
    _function("users", """
        INSERT INTO recommendation_user_generations(user_id) SELECT id FROM changed;
        RETURN NULL;""")
    _trigger("users", "INSERT", "users")
    _function("media", f"""
        PERFORM FROM changed LIMIT 1;
        IF FOUND THEN
            {_bump('catalog')}
            {_bump('content')}
        END IF;
        RETURN NULL;""")
    for table, (features, display) in MEDIA.items():
        for event in ("INSERT", "DELETE"):
            _trigger(table, event, "media")
        _media_update(table, features, display)
    for table, fields in INTERACTIONS.items():
        _interactions(table, fields)
    _function("reject_truncate", """
        RAISE EXCEPTION 'TRUNCATE blocked by recommendation tracking on %', TG_TABLE_NAME;""")
    for table in (*SOURCES, *STATE):
        op.execute(f"""CREATE TRIGGER rec_no_truncate BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION rec_reject_truncate()""")


def downgrade():
    for table in (*SOURCES, *STATE):
        op.execute(f"DROP TRIGGER rec_no_truncate ON {table}")
    for table in SOURCES:
        events = ("insert",) if table == "users" else ("insert", "update", "delete")
        for event in events:
            op.execute(f"DROP TRIGGER rec_{event} ON {table}")
    for table in MEDIA:
        op.execute(f"DROP FUNCTION rec_update_{table}()")
    for table in INTERACTIONS:
        op.execute(f"DROP FUNCTION rec_change_{table}()")
    for function in ("reject_truncate()", "users()", "media()", "preferences(integer[])"):
        op.execute(f"DROP FUNCTION rec_{function}")
    for table in reversed(STATE):
        op.drop_table(table)
