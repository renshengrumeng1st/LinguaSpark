"""Accounts, device pairing, review state and idempotent operations."""

from alembic import op
import sqlalchemy as sa


revision = "0001_review_sync"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "review_accounts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("openid", sa.String(128), nullable=False, unique=True),
        sa.Column("installation_id", sa.String(36), unique=True),
        sa.Column("desktop_token_hash", sa.String(64), unique=True),
        sa.Column("sequence", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "review_phone_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("review_accounts.id"), nullable=False),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
    )
    op.create_index("ix_review_phone_sessions_expires_at", "review_phone_sessions", ["expires_at"])
    op.create_table(
        "review_pairs",
        sa.Column("code_hash", sa.String(64), primary_key=True),
        sa.Column("secret_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("installation_id", sa.String(36), nullable=False),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("review_accounts.id")),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
        sa.Column("finished", sa.Boolean, nullable=False),
    )
    op.create_index("ix_review_pairs_expires_at", "review_pairs", ["expires_at"])
    op.create_table(
        "review_cards",
        sa.Column("account_id", sa.String(36), sa.ForeignKey("review_accounts.id"), primary_key=True),
        sa.Column("instance_id", sa.String(36), primary_key=True),
        sa.Column("version", sa.BigInteger, nullable=False),
        sa.Column("round_id", sa.String(36)),
        sa.Column("content", sa.JSON),
        sa.Column("schedule", sa.JSON),
        sa.Column("due_at", sa.BigInteger),
        sa.Column("removed", sa.Boolean, nullable=False),
    )
    op.create_index("idx_review_cards_due", "review_cards", ["account_id", "removed", "due_at", "instance_id"])
    op.create_index("idx_review_cards_version", "review_cards", ["account_id", "version"])
    op.create_table(
        "review_events",
        sa.Column("account_id", sa.String(36), sa.ForeignKey("review_accounts.id"), primary_key=True),
        sa.Column("event_id", sa.String(36), primary_key=True),
        sa.Column("instance_id", sa.String(36), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("result", sa.JSON, nullable=False),
    )


def downgrade():
    for name in ("review_events", "review_cards", "review_pairs", "review_phone_sessions", "review_accounts"):
        op.drop_table(name)
