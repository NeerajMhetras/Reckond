"""Private observations, consent and current feedback. No Phase 6 ranking inputs."""
import sqlalchemy as sa

from app.database.database import Base


class TrackingConsent(Base):
    __tablename__ = "tracking_consent"
    user_id = sa.Column(sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    enabled = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    version = sa.Column(sa.Uuid, nullable=False, server_default=sa.func.gen_random_uuid())
    changed_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class InteractionEvent(Base):
    __tablename__ = "interaction_events"
    user_id = sa.Column(sa.Integer, sa.ForeignKey("tracking_consent.user_id", ondelete="CASCADE"),
                        primary_key=True)
    event_id = sa.Column(sa.Uuid, primary_key=True)
    entertainment_id = sa.Column(sa.Integer, sa.ForeignKey("entertainment.id", ondelete="CASCADE"),
                                 nullable=False)
    kind = sa.Column(sa.String(24), nullable=False)
    received_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    consent_version = sa.Column(sa.Uuid, nullable=False)
    epoch = sa.Column(sa.Uuid, nullable=False)
    slate_id = sa.Column(sa.Uuid)
    position = sa.Column(sa.SmallInteger)
    __table_args__ = (
        sa.CheckConstraint("""(kind='detail_view' AND slate_id IS NULL AND position IS NULL)
            OR (kind IN ('recommendation_click','impression') AND slate_id IS NOT NULL
                AND position IS NOT NULL AND position BETWEEN 1 AND 10)""", name="ck_observation"),
        sa.UniqueConstraint("user_id", "slate_id", "entertainment_id", "kind", name="uq_slate_action"),
        sa.Index("ix_event_recent", "user_id", "received_at", "event_id"),
        sa.Index("ix_event_expiry", "received_at", "user_id", "event_id"),
        sa.Index("ix_event_media", "entertainment_id"),
    )


class ItemFeedback(Base):
    __tablename__ = "item_feedback"
    user_id = sa.Column(sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    entertainment_id = sa.Column(sa.Integer, sa.ForeignKey("entertainment.id", ondelete="CASCADE"),
                                 primary_key=True)
    state = sa.Column(sa.String(16), nullable=False)
    version = sa.Column(sa.Uuid, nullable=False, server_default=sa.func.gen_random_uuid())
    changed_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    expires_at = sa.Column(sa.DateTime(timezone=True))
    __table_args__ = (
        sa.CheckConstraint("""(state='dismiss' AND expires_at IS NOT NULL AND expires_at > changed_at)
            OR (state IN ('not_interested','none') AND expires_at IS NULL)""", name="ck_feedback"),
        sa.Index("ix_feedback_media", "entertainment_id"),
    )
