from alembic import op
from sqlalchemy import inspect

revision = "0002_polling"
down_revision = "0001_state"


def upgrade() -> None:
    op.execute("ALTER TABLE connection_health ADD COLUMN last_successful_sync_at REAL")
    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("connection_health")}
    for old, new in (
        ("last_event_error", "last_source_error"),
        ("last_event_error_at", "last_source_error_at"),
    ):
        if old in columns:
            op.execute(f"ALTER TABLE connection_health RENAME COLUMN {old} TO {new}")
    op.execute("""
        CREATE TABLE transaction_failure (
            provider TEXT NOT NULL,
            transaction_id TEXT NOT NULL,
            account_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            attempts INTEGER NOT NULL,
            last_error TEXT NOT NULL,
            last_attempt_at REAL NOT NULL,
            retry_at REAL NOT NULL,
            PRIMARY KEY (provider, transaction_id)
        )
    """)
    op.execute("""
        CREATE TABLE sync_run (
            id INTEGER PRIMARY KEY,
            mode TEXT NOT NULL,
            item_id TEXT,
            started_at REAL NOT NULL,
            finished_at REAL,
            status TEXT NOT NULL,
            counts TEXT,
            last_error TEXT
        )
    """)


def downgrade() -> None:
    raise RuntimeError("The polling migration preserves existing data and has no downgrade")
