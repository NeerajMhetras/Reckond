"""Consent-gated observations and reversible feedback. No ranking dependencies yet."""
from alembic import op

revision = "c72e4950d138"
down_revision = "b642df19a702"
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE TABLE tracking_consent (
        user_id integer PRIMARY KEY REFERENCES users ON DELETE CASCADE,
        enabled boolean NOT NULL DEFAULT false,
        version uuid NOT NULL DEFAULT gen_random_uuid(),
        changed_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""CREATE TABLE interaction_events (
        user_id integer REFERENCES tracking_consent ON DELETE CASCADE,
        event_id uuid, entertainment_id integer NOT NULL REFERENCES entertainment ON DELETE CASCADE,
        kind varchar(24) NOT NULL, received_at timestamptz NOT NULL DEFAULT now(),
        consent_version uuid NOT NULL, epoch uuid NOT NULL, slate_id uuid, position smallint,
        PRIMARY KEY (user_id,event_id),
        CONSTRAINT ck_observation CHECK (
            (kind='detail_view' AND slate_id IS NULL AND position IS NULL)
            OR (kind IN ('recommendation_click','impression') AND slate_id IS NOT NULL
                AND position IS NOT NULL AND position BETWEEN 1 AND 10)),
        CONSTRAINT uq_slate_action UNIQUE (user_id,slate_id,entertainment_id,kind)
    )""")
    op.execute("CREATE INDEX ix_event_recent ON interaction_events(user_id,received_at,event_id)")
    op.execute("CREATE INDEX ix_event_expiry ON interaction_events(received_at,user_id,event_id)")
    op.execute("CREATE INDEX ix_event_media ON interaction_events(entertainment_id)")
    op.execute("""CREATE TABLE item_feedback (
        user_id integer REFERENCES users ON DELETE CASCADE,
        entertainment_id integer REFERENCES entertainment ON DELETE CASCADE,
        state varchar(16) NOT NULL, version uuid NOT NULL DEFAULT gen_random_uuid(),
        changed_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz,
        PRIMARY KEY (user_id,entertainment_id),
        CONSTRAINT ck_feedback CHECK (
            (state='dismiss' AND expires_at IS NOT NULL AND expires_at > changed_at)
            OR (state IN ('not_interested','none') AND expires_at IS NULL))
    )""")
    op.execute("CREATE INDEX ix_feedback_media ON item_feedback(entertainment_id)")
    op.execute("""CREATE FUNCTION interaction_consent_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP='UPDATE' THEN
            IF NEW.user_id <> OLD.user_id THEN RAISE EXCEPTION 'Immutable owner'; END IF;
            IF NEW.enabled=OLD.enabled AND NEW.version=OLD.version THEN RETURN OLD; END IF;
        END IF;
        NEW.version := gen_random_uuid();
        NEW.changed_at := clock_timestamp();
        RETURN NEW;
    END $$""")
    op.execute("""CREATE FUNCTION interaction_observe_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path FROM CURRENT AS $$
    BEGIN
        IF TG_OP='UPDATE' THEN RAISE EXCEPTION 'Immutable observation'; END IF;
        PERFORM 1 FROM tracking_consent WHERE user_id=NEW.user_id AND enabled
            AND version=NEW.consent_version FOR UPDATE;
        IF NOT FOUND OR NOT EXISTS (SELECT FROM recommendation_tracking_epoch
            WHERE singleton AND epoch=NEW.epoch) THEN
            RAISE EXCEPTION 'Observation not authorized' USING ERRCODE='23514';
        END IF;
        NEW.received_at := clock_timestamp();
        RETURN NEW;
    END $$""")
    op.execute("""CREATE FUNCTION interaction_feedback_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP='UPDATE' THEN
            IF NEW.user_id <> OLD.user_id OR NEW.entertainment_id <> OLD.entertainment_id
                THEN RAISE EXCEPTION 'Immutable feedback owner or title'; END IF;
            IF OLD.state='not_interested' AND NEW.state='dismiss'
                THEN RAISE EXCEPTION 'Clear persistent feedback first' USING ERRCODE='23514'; END IF;
            IF OLD.state=NEW.state AND (OLD.expires_at IS NULL OR OLD.expires_at>clock_timestamp())
                THEN RETURN OLD; END IF;
        END IF;
        NEW.changed_at := clock_timestamp();
        NEW.version := gen_random_uuid();
        NEW.expires_at := CASE WHEN NEW.state='dismiss' THEN NEW.changed_at + interval '720 hours' END;
        RETURN NEW;
    END $$""")
    for table, name in (("tracking_consent", "consent"), ("interaction_events", "observe"),
                        ("item_feedback", "feedback")):
        op.execute(f"""CREATE TRIGGER interaction_guard BEFORE INSERT OR UPDATE ON {table}
            FOR EACH ROW EXECUTE FUNCTION interaction_{name}_guard()""")


def downgrade():
    for table, name in (("item_feedback", "feedback"), ("interaction_events", "observe"),
                        ("tracking_consent", "consent")):
        op.execute(f"DROP TABLE {table}")
        op.execute(f"DROP FUNCTION interaction_{name}_guard()")
