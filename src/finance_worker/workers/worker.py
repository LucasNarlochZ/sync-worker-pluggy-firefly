from collections.abc import Callable
from threading import Event
from time import time

import structlog
from sqlalchemy.exc import SQLAlchemyError

from finance_worker.config import Settings
from finance_worker.domain.errors import RemoteError
from finance_worker.repositories.state import State
from finance_worker.services.synchronization import Synchronizer

logger = structlog.get_logger()


class Worker:
    def __init__(self, settings: Settings, state: State, sync: Synchronizer):
        self.settings = settings
        self.state = state
        self.sync = sync

    def tick(self) -> bool:
        with self.state.db.sync_lock(blocking=False) as acquired:
            if not acquired or self.sync.stop():
                return False
            last_reconcile = max(
                self.state.run_time("last_successful_reconciliation"),
                self.state.run_time("last_reconciliation_attempt"),
            )
            due = time() - last_reconcile >= self.settings.reconciliation_interval_hours * 3600
            legacy_due = (
                not self.state.run_time("legacy_last_checked") and self.state.db.legacy_pending()
            )
            mode = "reconcile" if due or legacy_due else "sync"
            try:
                self.sync.run(mode=mode, locked=True)
            except RemoteError as error:
                logger.warning(
                    "poll", operation=mode, outcome="remote_error", status_code=error.status
                )
            return True

    def run(self, stop: Event, *, wait: Callable[[float], bool] | None = None) -> None:
        pause = wait or stop.wait
        interval = self.settings.sync_interval_minutes * 60
        while not stop.is_set():
            try:
                ran = self.tick()
            except SQLAlchemyError:
                logger.error("poll", operation="synchronize", outcome="database_error")
                ran = True
            if stop.is_set() or pause(interval if ran else min(5, interval)):
                return
