"""Run the actual Alembic DDL and trigger bodies in private PostgreSQL single-user mode."""
from postgres_migrations import migration
from test_generation_migrations import counts, preferences, value, HEAD, TITLES, USERS

REV = "c72e4950d138"
EVENT = """INSERT INTO interaction_events(user_id,event_id,entertainment_id,kind,
    received_at,consent_version,epoch)
    SELECT 1,gen_random_uuid(),1,'detail_view','2001-01-01',version,epoch
    FROM tracking_consent CROSS JOIN recommendation_tracking_epoch WHERE user_id=1;"""


def test_observation_database_contract(sql):
    sql(migration("upgrade", HEAD))
    sql(USERS + "\n\n" + TITLES)
    initial = counts(sql), preferences(sql)
    sql(migration("upgrade", f"{HEAD}:{REV}"))
    sql("INSERT INTO tracking_consent(user_id) VALUES (1);")
    sql(EVENT, rejected_by="Observation not authorized")
    sql("UPDATE tracking_consent SET enabled=true;")
    sql("BEGIN; " + EVENT + " ROLLBACK;")
    assert value(sql, "SELECT count(*) FROM interaction_events") == "0"
    sql(EVENT)
    assert value(sql, "SELECT received_at > now()-interval '1 minute' FROM interaction_events") == "t"
    sql("UPDATE interaction_events SET kind='impression';", rejected_by="Immutable observation",
        sqlstate="P0001")
    sql("INSERT INTO item_feedback(user_id,entertainment_id,state) VALUES (1,1,'dismiss');")
    before = value(sql, "SELECT version FROM item_feedback")
    sql("UPDATE item_feedback SET state='dismiss';")
    assert value(sql, "SELECT version FROM item_feedback") == before
    assert value(sql, "SELECT expires_at-changed_at=interval '720 hours' FROM item_feedback") == "t"
    sql("UPDATE item_feedback SET state='not_interested';")
    sql("UPDATE item_feedback SET state='dismiss';", rejected_by="Clear persistent feedback first")
    sql("UPDATE tracking_consent SET enabled=false;")
    sql(EVENT, rejected_by="Observation not authorized")
    assert (counts(sql), preferences(sql)) == initial
    sql("DELETE FROM entertainment WHERE id=1;")
    assert value(sql, "SELECT count(*) FROM interaction_events") == "0"
    assert value(sql, "SELECT count(*) FROM item_feedback") == "0"
    sql("DELETE FROM users WHERE id=1;")
    assert value(sql, "SELECT count(*) FROM tracking_consent") == "0"
    sql(migration("downgrade", f"{REV}:{HEAD}"))
    assert value(sql, "to_regclass('tracking_consent') IS NULL") == "t"
    sql(migration("upgrade", f"{HEAD}:{REV}"))
