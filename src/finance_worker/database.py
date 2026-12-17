import fcntl
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import time
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Connection, create_engine, event
from sqlalchemy.engine import make_url


class Database:
    def __init__(self, url: str):
        parsed = make_url(url)
        if (
            parsed.drivername not in ("sqlite", "sqlite+pysqlite")
            or not parsed.database
            or parsed.database == ":memory:"
            or parsed.host
            or parsed.query
        ):
            raise ValueError("DATABASE_URL must select a persistent local SQLite file")
        self.path = Path(parsed.database).resolve()
        self.engine = create_engine(parsed.set(database=str(self.path)), hide_parameters=True)
        event.listen(self.engine, "connect", self._setup)

    @staticmethod
    def _setup(connection: sqlite3.Connection, _: Any) -> None:
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")

    @staticmethod
    def _migration_config() -> Config:
        conf = Config()
        conf.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
        return conf

    @contextmanager
    def sync_lock(self, *, blocking: bool = True) -> Iterator[bool]:
        descriptor = os.open(f"{self.path}.sync.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True
        finally:
            os.close(descriptor)

    @staticmethod
    def _revision(conn: Connection) -> str | None:
        return MigrationContext.configure(conn).get_current_revision()

    def _upgrade(self, conn: Connection, revision: str) -> None:
        config = self._migration_config()
        config.attributes["connection"] = conn
        command.upgrade(config, revision)

    def migrate(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.sync_lock(), self.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.commit()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            revision = self._revision(conn)
            if revision in {"0003_retire_inbox", "0004_savings"}:
                self._upgrade(conn, "head")
            elif revision != "0005_expense_approval":
                self._upgrade(conn, "0002_polling")
                if not conn.exec_driver_sql(
                    "SELECT 1 FROM event_inbox WHERE status <> 'completed' LIMIT 1"
                ).first():
                    self._upgrade(conn, "head")
            conn.commit()

    def ready(self) -> bool:
        if not self.path.is_file():
            return False
        with self.engine.connect() as conn:
            return (
                self._revision(conn) in {"0002_polling", "0005_expense_approval"}
                and conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
            )

    def legacy_pending(self) -> int:
        with self.engine.connect() as conn:
            if self._revision(conn) != "0002_polling":
                return 0
            return int(
                conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM event_inbox WHERE status <> 'completed'"
                ).scalar_one()
            )

    def complete_legacy(self, items: set[str], observed: dict[str, set[str]]) -> bool:
        with self.write() as conn:
            if self._revision(conn) != "0002_polling":
                return True
            rows = conn.exec_driver_sql("""
                SELECT item_id, event_type, payload FROM event_inbox WHERE status <> 'completed'
            """).mappings()
            for row in rows:
                if row["item_id"] not in items:
                    return False
                if row["event_type"].startswith("transactions/"):
                    try:
                        payload = json.loads(row["payload"])
                        ids = payload.get("transactionIds")
                        account = payload.get("accountId")
                        confirmed = observed.get(account, set())
                        if not ids or not isinstance(ids, list) or not set(ids) <= confirmed:
                            return False
                    except (ValueError, TypeError, AttributeError):
                        return False
                elif not row["event_type"].startswith("item/"):
                    return False
            conn.exec_driver_sql(
                "INSERT OR REPLACE INTO run_state VALUES ('legacy_inbox_verified', ?)", (time(),)
            )
            self._upgrade(conn, "head")
        return True

    @contextmanager
    def write(self) -> Iterator[Connection]:
        with self.engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            yield conn
