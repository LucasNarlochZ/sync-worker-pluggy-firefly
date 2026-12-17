from alembic import op

revision = "0005_expense_approval"
down_revision = "0004_savings"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE expense_approval (
            provider TEXT NOT NULL, transaction_id TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL, approved_at REAL NOT NULL,
            PRIMARY KEY (provider, transaction_id)
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a backup to downgrade expense approval state")
