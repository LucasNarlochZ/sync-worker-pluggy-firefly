from alembic import op

revision = "0004_savings"
down_revision = "0003_retire_inbox"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE counterparty_alias (
            alias_key TEXT PRIMARY KEY, name TEXT NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE counterparty_mapping (
            kind TEXT NOT NULL, name_key TEXT NOT NULL, name TEXT NOT NULL,
            firefly_account_id TEXT NOT NULL, PRIMARY KEY (kind, name_key)
        )
    """)
    op.execute("""
        CREATE TABLE savings_mapping (
            id INTEGER PRIMARY KEY, provider TEXT NOT NULL DEFAULT 'pluggy',
            provider_item_id TEXT NOT NULL, source_provider_account_id TEXT NOT NULL,
            provider_account_id TEXT, provider_investment_id TEXT,
            source_firefly_account_id TEXT NOT NULL, savings_firefly_account_id TEXT NOT NULL,
            firefly_piggy_bank_id TEXT, detection_rules TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            strategy TEXT, start_date TEXT, opening_balance TEXT, opening_allocation TEXT
        )
    """)
    op.execute("""
        CREATE TABLE savings_movement (
            canonical_id TEXT PRIMARY KEY,
            mapping_id INTEGER NOT NULL REFERENCES savings_mapping(id),
            source_id TEXT NOT NULL, destination_id TEXT NOT NULL, currency TEXT NOT NULL,
            expected_amount TEXT NOT NULL, piggy_bank_id TEXT,
            firefly_group_id TEXT, firefly_journal_id TEXT, event_id TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a backup to downgrade savings synchronization state")
