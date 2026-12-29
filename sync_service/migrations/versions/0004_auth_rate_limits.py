"""Add shared request counters for login and pairing."""

from alembic import op
import sqlalchemy as sa


revision = "0004_auth_rate_limits"
down_revision = "0003_individual_accounts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "review_rate_limit_buckets",
        sa.Column("bucket_key", sa.String(64), primary_key=True),
        sa.Column("expires_at", sa.BigInteger(), primary_key=True),
        sa.Column("request_count", sa.Integer(), nullable=False),
    )
    op.create_index("ix_review_rate_limit_buckets_expires_at", "review_rate_limit_buckets", ["expires_at"])


def downgrade():
    op.drop_table("review_rate_limit_buckets")
