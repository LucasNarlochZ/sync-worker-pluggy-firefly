from alembic import op

revision = "0003_retire_inbox"
down_revision = "0002_polling"


def upgrade() -> None:
    connection = op.get_bind()
    pending = connection.exec_driver_sql(
        "SELECT 1 FROM event_inbox WHERE status <> 'completed' LIMIT 1"
    ).first()
    verified = connection.exec_driver_sql(
        "SELECT 1 FROM run_state WHERE key = 'legacy_inbox_verified'"
    ).first()
    if pending and not verified:
        raise RuntimeError("Reconcile outstanding legacy transactions before retiring the inbox")
    op.drop_table("event_inbox")


def downgrade() -> None:
    raise RuntimeError("The retired inbox is only available from backup")
