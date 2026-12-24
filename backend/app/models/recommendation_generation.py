"""PostgreSQL-owned recommendation change tracking."""
import sqlalchemy as sa

from app.database.database import Base


class RecommendationGeneration(Base):
    __tablename__ = "recommendation_generations"
    name = sa.Column(sa.String(32), primary_key=True)
    generation = sa.Column(sa.BigInteger, nullable=False)
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    __table_args__ = (
        sa.CheckConstraint("generation >= 0", name="ck_rec_generation"),
        sa.CheckConstraint("name IN ('catalog', 'content', 'ratings')", name="ck_rec_source"),
    )


class RecommendationUserGeneration(Base):
    __tablename__ = "recommendation_user_generations"
    user_id = sa.Column(sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    preference_generation = sa.Column(sa.BigInteger, nullable=False, server_default="1")
    account_revision = sa.Column(sa.UUID, nullable=False, server_default=sa.func.gen_random_uuid())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    __table_args__ = (sa.CheckConstraint("preference_generation >= 0", name="ck_rec_preference"),)


class RecommendationTrackingEpoch(Base):
    __tablename__ = "recommendation_tracking_epoch"
    singleton = sa.Column(sa.Boolean, primary_key=True, server_default=sa.true())
    epoch = sa.Column(sa.UUID, nullable=False, server_default=sa.func.gen_random_uuid())
    __table_args__ = (sa.CheckConstraint("singleton", name="ck_rec_singleton"),)
