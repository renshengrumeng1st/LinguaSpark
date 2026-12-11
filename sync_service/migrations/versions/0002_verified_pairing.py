"""Record the approved desktop and comparison code for pending pairings."""

from alembic import op
import sqlalchemy as sa


revision = "0002_verified_pairing"
down_revision = "0001_review_sync"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("review_pairs", sa.Column("mode", sa.String(8), server_default="bind", nullable=False))
    op.add_column("review_pairs", sa.Column("verification_code", sa.String(6)))
    op.add_column("review_pairs", sa.Column("previous_installation_id", sa.String(36)))
    op.add_column("review_pairs", sa.Column("previous_desktop_token_hash", sa.String(64)))
    # Tickets issued before comparison was available must be regenerated.
    # Desktop authorizations are persisted separately in review_accounts.
    op.execute(sa.text("UPDATE review_pairs SET expires_at = 0"))


def downgrade():
    op.drop_column("review_pairs", "previous_desktop_token_hash")
    op.drop_column("review_pairs", "previous_installation_id")
    op.drop_column("review_pairs", "verification_code")
    op.drop_column("review_pairs", "mode")
