"""Give browser members independent identities and make sessions revocable."""

from uuid import uuid4

from alembic import op
import sqlalchemy as sa


revision = "0003_individual_accounts"
down_revision = "0002_verified_pairing"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "review_web_members",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("review_accounts.id"), nullable=False),
        sa.Column("login_key_hash", sa.String(64)),
        sa.UniqueConstraint("account_id", name="uq_review_web_members_account"),
        sa.UniqueConstraint("login_key_hash", name="uq_review_web_members_key"),
    )

    # Invalidate shared preview sign-ins and pending pair claims while preserving the deck and its bound desktop.
    op.execute(sa.text("""
        DELETE FROM review_phone_sessions WHERE account_id IN (
            SELECT id FROM review_accounts WHERE openid = 'browser-preview'
        )
    """))
    op.execute(sa.text("""
        DELETE FROM review_pairs WHERE account_id IN (
            SELECT id FROM review_accounts WHERE openid = 'browser-preview'
        )
    """))

    op.add_column("review_pairs", sa.Column("claim_session_id", sa.String(36)))
    op.execute(sa.text("UPDATE review_pairs SET expires_at = 0 WHERE finished = false"))
    op.add_column("review_phone_sessions", sa.Column("id", sa.String(36)))
    op.add_column("review_phone_sessions", sa.Column("created_at", sa.BigInteger()))
    if op.get_context().dialect.name == "postgresql":
        # A SQL-only backfill also works when Alembic is generating an offline upgrade script.
        op.execute(sa.text("""
            UPDATE review_phone_sessions
            SET id = CAST(gen_random_uuid() AS varchar(36)), created_at = expires_at - 2592000
        """))
    else:
        connection = op.get_bind()
        hashes = connection.execute(sa.text("SELECT token_hash FROM review_phone_sessions")).scalars().all()
        if hashes:
            connection.execute(sa.text("""
                UPDATE review_phone_sessions SET id = :session_id, created_at = expires_at - 2592000
                WHERE token_hash = :old_token_hash
            """), [{"session_id": str(uuid4()), "old_token_hash": value} for value in hashes])
    with op.batch_alter_table("review_phone_sessions") as batch:
        batch.alter_column("id", existing_type=sa.String(36), nullable=False)
        batch.alter_column("created_at", existing_type=sa.BigInteger(), nullable=False)
        batch.create_unique_constraint("uq_review_phone_sessions_id", ["id"])
        batch.create_index("idx_review_phone_sessions_account_expiry", ["account_id", "expires_at"])


def downgrade():
    with op.batch_alter_table("review_phone_sessions") as batch:
        batch.drop_index("idx_review_phone_sessions_account_expiry")
        batch.drop_constraint("uq_review_phone_sessions_id", type_="unique")
        batch.drop_column("created_at")
        batch.drop_column("id")
    op.drop_column("review_pairs", "claim_session_id")
    op.drop_table("review_web_members")
