from alembic import op

revision = "0001_state"
down_revision = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE event_inbox (
            id INTEGER PRIMARY KEY, provider_event_id TEXT UNIQUE,
            fingerprint TEXT NOT NULL UNIQUE, event_type TEXT NOT NULL,
            item_id TEXT NOT NULL, payload TEXT NOT NULL,
            status TEXT NOT NULL CHECK (
                status IN ('pending', 'processing', 'completed', 'failed', 'dead_letter')
            ),
            attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL,
            processing_started_at REAL, lease_expires_at REAL, claim_token TEXT,
            created_at REAL NOT NULL, processed_at REAL, last_error TEXT,
            notified_at REAL
        )
    """)
    op.execute("CREATE INDEX event_due ON event_inbox(status, available_at, lease_expires_at)")
    op.execute("""
        CREATE TABLE account_mapping (
            pluggy_account_id TEXT PRIMARY KEY, firefly_account_id TEXT NOT NULL,
            item_id TEXT NOT NULL, since TEXT, active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX active_destination
        ON account_mapping(firefly_account_id) WHERE active = 1
    """)
    op.execute("""
        CREATE TABLE connection_health (
            item_id TEXT PRIMARY KEY, status TEXT NOT NULL, consent_expires_at TEXT,
            source_synced_at TEXT, checked_at REAL NOT NULL,
            last_event_error TEXT, last_event_error_at REAL
        )
    """)
    op.execute("""
        CREATE TABLE transaction_mapping (
            provider TEXT NOT NULL, provider_transaction_id TEXT NOT NULL,
            provider_account_id TEXT NOT NULL, canonical_id TEXT NOT NULL,
            firefly_group_id TEXT, firefly_journal_id TEXT,
            source_fingerprint TEXT, source_values TEXT,
            status TEXT NOT NULL, review_reason TEXT, created_at REAL NOT NULL,
            last_synchronized_at REAL, updated_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (provider, provider_transaction_id),
            CHECK ((firefly_group_id IS NULL) = (firefly_journal_id IS NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX canonical_journal
        ON transaction_mapping(firefly_journal_id)
        WHERE provider_transaction_id = canonical_id AND firefly_journal_id IS NOT NULL
    """)
    op.execute("CREATE INDEX transaction_canonical ON transaction_mapping(provider, canonical_id)")
    op.execute("""
        CREATE TABLE write_intent (
            canonical_id TEXT PRIMARY KEY, created_at REAL NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE notification (
            key TEXT PRIMARY KEY, suppress_until REAL NOT NULL
        )
    """)
    op.execute("CREATE TABLE run_state (key TEXT PRIMARY KEY, value REAL NOT NULL)")


def downgrade() -> None:
    for name in (
        "run_state",
        "notification",
        "write_intent",
        "transaction_mapping",
        "connection_health",
        "account_mapping",
        "event_inbox",
    ):
        op.drop_table(name)
