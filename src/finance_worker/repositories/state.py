import json
from time import time

from finance_worker.clients.firefly import Journal
from finance_worker.database import Database
from finance_worker.domain.transactions import Record, Transaction


class State:
    def __init__(self, db: Database):
        self.db = db

    def rows(self, sql: str, args: tuple = ()) -> list[Record]:
        with self.db.engine.connect() as conn:
            return [dict(row) for row in conn.exec_driver_sql(sql, args).mappings()]

    def write(self, sql: str, args: tuple = ()) -> bool:
        with self.db.write() as conn:
            return conn.exec_driver_sql(sql, args).rowcount > 0

    def finance_ready(self) -> bool:
        return bool(self.rows("SELECT 1 FROM sqlite_master WHERE name='savings_mapping'"))

    def expense_approvals(self) -> dict[str, str]:
        if not self.rows("SELECT 1 FROM sqlite_master WHERE name='expense_approval'"):
            return {}
        return {
            row["transaction_id"]: row["source_fingerprint"]
            for row in self.rows("SELECT * FROM expense_approval WHERE provider='pluggy'")
        }

    def approve_expenses(self, transactions: list[Transaction]) -> None:
        with self.db.write() as conn:
            for tx in transactions:
                eligible = (
                    tx.provider == "pluggy"
                    and tx.status == "POSTED"
                    and tx.direction == "out"
                    and tx.metadata["operation"] in ("PIX", "BOLETO")
                )
                if not eligible:
                    raise ValueError("Only posted outgoing PIX and boleto payments can be approved")
                written = conn.exec_driver_sql(
                    """
                    INSERT INTO expense_approval
                    SELECT provider, provider_transaction_id, source_fingerprint, ?
                    FROM transaction_mapping
                    WHERE provider=? AND provider_transaction_id=? AND provider_account_id=?
                        AND source_fingerprint=? AND firefly_group_id IS NULL
                        AND status='review' AND review_reason='unmatched_or_ambiguous_movement'
                    ON CONFLICT(provider, transaction_id) DO UPDATE SET
                        source_fingerprint=excluded.source_fingerprint,
                        approved_at=excluded.approved_at
                    """,
                    (time(), tx.provider, tx.external_id, tx.account_id, tx.fingerprint),
                ).rowcount
                if written != 1:
                    raise ValueError("Expense approval requires a matching unlinked review entry")

    def counterparty_aliases(self) -> dict[str, str]:
        if not self.finance_ready():
            return {}
        return {
            row["alias_key"]: row["name"]
            for row in self.rows("SELECT * FROM counterparty_alias ORDER BY alias_key")
        }

    def set_counterparty_alias(self, alias: str, name: str) -> None:
        key, display = " ".join(alias.split()).casefold(), " ".join(name.split())
        if not key or not display or len(display) > 255:
            raise ValueError("Invalid counterparty alias")
        self.write(
            "INSERT INTO counterparty_alias VALUES (?, ?) ON CONFLICT(alias_key) "
            "DO UPDATE SET name=excluded.name",
            (key, display),
        )

    def failures(self, *, limit: int | None = None) -> list[Record]:
        query = "SELECT * FROM transaction_failure ORDER BY retry_at, transaction_id"
        if limit is not None:
            return self.rows(query + " LIMIT ?", (limit,))
        return self.rows(query)

    def fail_transaction(
        self, tx: Transaction, item_id: str, error: str, attempts: int, retry_at: float
    ) -> None:
        self.write(
            """
            INSERT INTO transaction_failure VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, transaction_id) DO UPDATE SET
                account_id=excluded.account_id, item_id=excluded.item_id,
                attempts=excluded.attempts, last_error=excluded.last_error,
                last_attempt_at=excluded.last_attempt_at, retry_at=excluded.retry_at
        """,
            (
                tx.provider,
                tx.external_id,
                tx.account_id,
                item_id,
                attempts,
                error,
                time(),
                retry_at,
            ),
        )

    def clear_failure(self, transaction_id: str) -> None:
        self.write(
            "DELETE FROM transaction_failure WHERE provider='pluggy' AND transaction_id=?",
            (transaction_id,),
        )

    def start_run(self, mode: str, item_id: str | None) -> int:
        with self.db.write() as conn:
            return int(
                conn.exec_driver_sql(
                    """
                INSERT INTO sync_run (mode, item_id, started_at, status) VALUES (?, ?, ?, 'running')
                RETURNING id
            """,
                    (mode, item_id, time()),
                ).scalar_one()
            )

    def finish_run(
        self,
        run_id: int,
        status: str,
        counts: dict[str, int],
        error: str | None = None,
    ) -> None:
        self.write(
            """
            UPDATE sync_run SET finished_at=?, status=?, counts=?, last_error=? WHERE id=?
        """,
            (time(), status, json.dumps(counts, sort_keys=True), error, run_id),
        )

    def interrupt_runs(self) -> None:
        self.write(
            """
            UPDATE sync_run SET finished_at=?, status='interrupted', last_error='Process exited'
            WHERE status='running'
        """,
            (time(),),
        )

    def sync_history(self, limit: int = 10) -> list[Record]:
        runs = self.rows("SELECT * FROM sync_run ORDER BY id DESC LIMIT ?", (limit,))
        for row in runs:
            if row["counts"]:
                row["counts"] = json.loads(row["counts"])
        return runs

    def item_synchronized(self, item_id: str, now: float) -> None:
        self.write(
            "UPDATE connection_health SET last_successful_sync_at=? WHERE item_id=?", (now, item_id)
        )

    def mappings(self) -> dict[str, Record]:
        return {
            row["pluggy_account_id"]: row
            for row in self.rows(
                "SELECT * FROM account_mapping WHERE active=1 ORDER BY pluggy_account_id"
            )
        }

    def map_account(
        self,
        account_id: str,
        item_id: str,
        target_id: str,
        since: str | None,
    ) -> None:
        with self.db.write() as conn:
            previous = list(
                conn.exec_driver_sql(
                    """
                SELECT * FROM account_mapping WHERE firefly_account_id=? OR pluggy_account_id=?
            """,
                    (target_id, account_id),
                ).mappings()
            )
            for row in previous:
                if row["pluggy_account_id"] == account_id:
                    if row["firefly_account_id"] != target_id or row["item_id"] != item_id:
                        raise ValueError("Existing source mapping points to a different account")
                    if row["since"] != since:
                        raise ValueError("Existing source mapping already has a different cutoff")
                else:
                    if row["active"]:
                        raise ValueError("Firefly account already has an active source mapping")
                    if not since:
                        raise ValueError("A replacement source account requires an explicit --from")
            conn.exec_driver_sql(
                """
                INSERT INTO account_mapping VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(pluggy_account_id) DO UPDATE SET active=1
            """,
                (account_id, target_id, item_id, since, time()),
            )

    def unmap_account(self, account_id: str) -> bool:
        return self.write(
            """
            UPDATE account_mapping SET active=0 WHERE pluggy_account_id=? AND active=1
        """,
            (account_id,),
        )

    def health(
        self,
        item_id: str,
        status: str,
        expiration: str | None = None,
        source_synced: str | None = None,
    ) -> None:
        self.write(
            """
            INSERT INTO connection_health
                (item_id, status, consent_expires_at, source_synced_at, checked_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(item_id) DO UPDATE SET status=excluded.status,
                consent_expires_at=excluded.consent_expires_at,
                source_synced_at=COALESCE(excluded.source_synced_at,
                    connection_health.source_synced_at), checked_at=excluded.checked_at
        """,
            (item_id, status, expiration, source_synced, time()),
        )

    def transactions(self) -> dict[str, Record]:
        return {
            row["provider_transaction_id"]: row
            for row in self.rows("SELECT * FROM transaction_mapping WHERE provider='pluggy'")
        }

    def reviews(self, limit: int) -> list[Record]:
        return self.rows(
            """
            SELECT provider_transaction_id, provider_account_id, status, review_reason,
                firefly_group_id, firefly_journal_id
            FROM transaction_mapping WHERE review_reason IS NOT NULL
            ORDER BY created_at DESC LIMIT ?
        """,
            (limit,),
        )

    def record_source_status(
        self,
        tx_id: str,
        account_id: str,
        reason: str | None,
        *,
        status: str = "review",
        fingerprint: str | None = None,
    ) -> None:
        self.write(
            """
            INSERT INTO transaction_mapping (provider, provider_transaction_id,
                provider_account_id, canonical_id, status, review_reason, created_at,
                source_fingerprint)
            VALUES ('pluggy', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, provider_transaction_id) DO UPDATE SET
                status=excluded.status, review_reason=excluded.review_reason,
                source_fingerprint=CASE
                    WHEN firefly_journal_id IS NULL AND NOT EXISTS (
                        SELECT 1 FROM write_intent
                        WHERE write_intent.canonical_id=transaction_mapping.canonical_id
                    ) THEN COALESCE(excluded.source_fingerprint, source_fingerprint)
                    ELSE source_fingerprint END
        """,
            (tx_id, account_id, tx_id, status, reason, time(), fingerprint),
        )

    def begin_create(self, canonical: str, transactions: list[Transaction]) -> None:
        with self.db.write() as conn:
            conn.exec_driver_sql("INSERT INTO write_intent VALUES (?, ?)", (canonical, time()))
            for tx in transactions:
                conn.exec_driver_sql(
                    """
                    INSERT INTO transaction_mapping (provider, provider_transaction_id,
                        provider_account_id, canonical_id, status, created_at, source_values,
                        source_fingerprint)
                    VALUES (?, ?, ?, ?, 'creating', ?, ?, ?)
                    ON CONFLICT(provider, provider_transaction_id) DO UPDATE SET
                        canonical_id=excluded.canonical_id, status='creating',
                        source_values=excluded.source_values,
                        source_fingerprint=excluded.source_fingerprint
                """,
                    (
                        tx.provider,
                        tx.external_id,
                        tx.account_id,
                        canonical,
                        time(),
                        json.dumps(tx.source_values),
                        tx.fingerprint,
                    ),
                )

    def release_create(self, canonical: str) -> bool:
        return self.write("DELETE FROM write_intent WHERE canonical_id=?", (canonical,))

    def intents(self) -> set[str]:
        return {row["canonical_id"] for row in self.rows("SELECT canonical_id FROM write_intent")}

    def recover_create(self, canonical: str, journal: Journal) -> None:
        with self.db.write() as conn:
            conn.exec_driver_sql(
                """
                UPDATE transaction_mapping
                SET firefly_group_id=?, firefly_journal_id=?, status='synced', review_reason=NULL,
                    last_synchronized_at=?
                WHERE provider='pluggy' AND canonical_id=? AND firefly_journal_id IS NULL
            """,
                (journal.group_id, journal.journal_id, time(), canonical),
            )
            conn.exec_driver_sql(
                """
                DELETE FROM transaction_failure WHERE provider='pluggy' AND transaction_id IN (
                    SELECT provider_transaction_id FROM transaction_mapping
                    WHERE provider='pluggy' AND canonical_id=?
                )
            """,
                (canonical,),
            )
            conn.exec_driver_sql("DELETE FROM write_intent WHERE canonical_id=?", (canonical,))

    def synchronized(
        self,
        canonical: str,
        transactions: list[Transaction],
        journal: Journal,
        *,
        updated: bool = False,
    ) -> None:
        now = time()
        with self.db.write() as conn:
            for tx in transactions:
                conn.exec_driver_sql(
                    """
                    INSERT INTO transaction_mapping (provider, provider_transaction_id,
                        provider_account_id, canonical_id, firefly_group_id, firefly_journal_id,
                        source_fingerprint, source_values, status, created_at, last_synchronized_at,
                        updated_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'synced', ?, ?, ?)
                    ON CONFLICT(provider, provider_transaction_id) DO UPDATE SET
                        canonical_id=excluded.canonical_id,
                        firefly_group_id=excluded.firefly_group_id,
                        firefly_journal_id=excluded.firefly_journal_id,
                        source_fingerprint=excluded.source_fingerprint,
                        source_values=excluded.source_values, status='synced', review_reason=NULL,
                        last_synchronized_at=excluded.last_synchronized_at,
                        updated_count=transaction_mapping.updated_count+excluded.updated_count
                """,
                    (
                        tx.provider,
                        tx.external_id,
                        tx.account_id,
                        canonical,
                        journal.group_id,
                        journal.journal_id,
                        tx.fingerprint,
                        json.dumps(tx.source_values),
                        now,
                        now,
                        int(updated and tx.external_id == canonical),
                    ),
                )
            conn.exec_driver_sql("DELETE FROM write_intent WHERE canonical_id=?", (canonical,))

    def run_time(self, key: str) -> float:
        rows = self.rows("SELECT value FROM run_state WHERE key=?", (key,))
        return float(rows[0]["value"]) if rows else 0

    def set_run_time(self, key: str, now: float) -> None:
        self.write(
            """
            INSERT INTO run_state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
            (key, now),
        )

    def reserve_notice(self, key: str, now: float, duration: float) -> bool:
        return self.write(
            """
            INSERT INTO notification VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET suppress_until=excluded.suppress_until
            WHERE notification.suppress_until<=?
        """,
            (key, now + duration, now),
        )
