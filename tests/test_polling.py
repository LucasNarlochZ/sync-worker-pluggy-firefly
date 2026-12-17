from pathlib import Path
from threading import Event

from test_sync import integration as integration

from finance_worker.workers.worker import Worker


def test_runs_on_startup_and_after_interval_with_late_transaction(integration):
    api, state, sync = integration
    calls = 0

    def wait(seconds: float) -> bool:
        nonlocal calls
        assert seconds == 3600
        calls += 1
        if calls == 1:
            original = api.source["transaction"]
            api.source["transactions"] = [
                original,
                {**original, "id": "late", "date": "2026-01-03T12:00:00Z"},
            ]
            return False
        return True

    Worker(sync.settings, state, sync).run(Event(), wait=wait)
    assert len(api.firefly_writes) == 2
    assert [run["mode"] for run in state.sync_history()] == ["sync", "reconcile"]
    assert state.rows("SELECT last_successful_sync_at FROM connection_health")[0][
        "last_successful_sync_at"
    ]


def test_due_reconciliation_is_one_poll_even_after_extended_downtime(integration):
    api, state, sync = integration
    state.set_run_time("last_successful_reconciliation", 1)
    Worker(sync.settings, state, sync).tick()
    assert len(state.sync_history()) == 1
    assert state.sync_history()[0]["mode"] == "reconcile"
    assert len(api.firefly_writes) == 1


def test_worker_shutdown_while_waiting_leaves_no_extra_run(integration):
    api, state, sync = integration
    stopped = Event()
    stopped.set()
    Worker(sync.settings, state, sync).run(stopped)
    assert not api.firefly_writes
    assert state.sync_history() == []


def test_manual_read_preview_does_not_record_a_run(integration):
    api, state, sync = integration
    assert sync.run(mode="reconcile", dry_run=True)["would_import"] == 1
    assert state.sync_history() == []
    assert state.rows("SELECT * FROM connection_health") == []
    assert not api.firefly_writes


def test_migration_preserves_mappings_and_keeps_unconfirmed_inbox(tmp_path: Path):
    from alembic import command

    from finance_worker.database import Database
    from finance_worker.repositories.state import State

    db = Database(f"sqlite:///{tmp_path}/finance.db")
    with db.engine.begin() as connection:
        config = db._migration_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "0001_state")
        connection.exec_driver_sql("""
            INSERT INTO account_mapping VALUES ('bank', '1', 'item', NULL, 1, 1)
        """)
        connection.exec_driver_sql("""
            INSERT INTO transaction_mapping (provider, provider_transaction_id,
              provider_account_id, canonical_id, status, created_at, firefly_group_id,
              firefly_journal_id, source_fingerprint)
            VALUES ('pluggy', 'old', 'bank', 'old', 'synced', 1, '1', '1', 'fingerprint')
        """)
        connection.exec_driver_sql("""
            INSERT INTO event_inbox (fingerprint, event_type, item_id, payload,
              status, available_at, created_at)
            VALUES ('fp', 'transactions/updated', 'item',
              '{"accountId":"bank","transactionIds":["later"]}', 'pending', 1, 1)
        """)
    db.migrate()
    state = State(db)
    assert db.ready()
    assert state.mappings()["bank"]["firefly_account_id"] == "1"
    assert state.transactions()["old"]["source_fingerprint"] == "fingerprint"
    assert db.legacy_pending() == 1
    assert not db.complete_legacy({"item"}, {"bank": set()})
    assert db.complete_legacy({"item"}, {"bank": {"later"}})
    assert db.legacy_pending() == 0
    assert state.transactions()["old"]["firefly_journal_id"] == "1"


def test_failed_transaction_is_persisted_and_retry_does_not_block_others(integration, monkeypatch):
    import httpx

    from finance_worker.clients.firefly import Firefly

    api, state, sync = integration
    original = api.source["transaction"]
    api.source["transactions"] = [original, {**original, "id": "unrelated"}]
    failing = True

    def serve(request: httpx.Request) -> httpx.Response:
        if failing and request.method == "POST" and b"pluggy:purchase" in request.content:
            return httpx.Response(429, headers={"Retry-After": "60"})
        return api.handle(request)

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        monkeypatch.setattr(sync, "firefly", Firefly(http, "https://firefly.test", "token"))
        assert sync.run()["failures"] == 1
        assert len(api.journals) == 1
        assert state.failures()[0]["transaction_id"] == "purchase"
        assert not state.rows("SELECT last_successful_sync_at FROM connection_health")[0][
            "last_successful_sync_at"
        ]
        failing = False
        assert sync.run(mode="retry", transaction_id="purchase")["imported"] == 1
        assert state.failures() == []
    assert len(api.journals) == 2


def test_safe_http_read_retries_and_honors_retry_after():
    import httpx

    from finance_worker.clients.http import RetryPolicy, send

    waits = []
    calls = 0

    def answer(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "4"})
        if calls == 2:
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json={"ok": True})

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return False

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        policy = RetryPolicy(3, 1, 5, wait)
        assert send(http, "Pluggy", "read", "GET", "https://api.pluggy.ai", retry=policy)
    assert calls == 3
    assert waits[0] >= 4
    assert 1 <= waits[1] <= 5


def test_partial_pluggy_account_failure_still_imports_healthy_account(integration, monkeypatch):
    import httpx

    from finance_worker.clients.pluggy import Pluggy

    api, state, sync = integration
    api.source["accounts"] = [api.source["account"], {**api.source["account"], "id": "unavailable"}]
    api.firefly_accounts["5"] = api.firefly_accounts["1"].copy()
    state.map_account("unavailable", "item", "5", None)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("accountId") == "unavailable":
            return httpx.Response(503)
        return api.handle(request)

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        monkeypatch.setattr(sync, "pluggy", Pluggy(http, "id", "secret"))
        summary = sync.run(mode="reconcile")
    assert summary["failed_items"] == 1
    assert summary["imported"] == 1
    assert state.sync_history()[0]["status"] == "partial"
    assert not state.run_time("last_successful_reconciliation")


def test_firefly_unavailability_records_pending_transactions(integration, monkeypatch):
    import httpx

    from finance_worker.clients.firefly import Firefly

    api, state, sync = integration

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("private route unavailable", request=request)

    with httpx.Client(transport=httpx.MockTransport(offline)) as http:
        healthy = sync.firefly
        monkeypatch.setattr(sync, "firefly", Firefly(http, "https://firefly.test", "token"))
        first = sync.run()
        assert first["failures"] == 1
        assert state.failures()[0]["transaction_id"] == "purchase"
        monkeypatch.setattr(sync, "firefly", healthy)
    sync.run(mode="retry")
    assert state.failures() == []
    assert len(api.firefly_writes) == 1


def test_discord_notifications_are_deduplicated_for_expired_connections(integration):
    import httpx

    from finance_worker.clients.discord import Discord

    api, _, sync = integration
    api.source["item"]["consentExpiresAt"] = "2000-01-01T00:00:00Z"
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "discord.com"
        sent.append(request.content)
        return httpx.Response(200, json={"id": "message"})

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        sync.discord = Discord(http, "https://discord.com/api/webhooks/1/fake-token")
        sync.run()
        sync.run()
    assert len(sent) == 1
    assert b"authorization_expired" in sent[0]
    assert b"fake-token" not in sent[0]


def test_shutdown_during_history_preserves_pending_work_until_restart(integration, monkeypatch):
    import httpx

    from finance_worker.clients.pluggy import Pluggy

    api, state, sync = integration
    stop = Event()

    def answer(request: httpx.Request) -> httpx.Response:
        result = api.handle(request)
        if request.url.path == "/v2/transactions":
            stop.set()
        return result

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        healthy = sync.pluggy
        monkeypatch.setattr(sync, "pluggy", Pluggy(http, "id", "secret"))
        sync.stop = stop.is_set
        Worker(sync.settings, state, sync).run(stop)
        monkeypatch.setattr(sync, "pluggy", healthy)
    assert state.sync_history()[0]["status"] == "interrupted"
    assert not api.firefly_writes
    stop.clear()
    Worker(sync.settings, state, sync).tick()
    assert len(api.firefly_writes) == 1


def test_crash_recovery_even_when_transaction_has_aged_out(integration, monkeypatch):
    import pytest

    api, state, sync = integration
    real_sync = state.synchronized

    def crash(*_args, **_kwargs):
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(state, "synchronized", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        sync.run()
    monkeypatch.setattr(state, "synchronized", real_sync)
    api.source["transactions"] = []
    sync.run()
    assert state.intents() == set()
    assert state.transactions()["purchase"]["firefly_journal_id"] == "journal-1"
    assert len(api.firefly_writes) == 1


def test_failed_reconciliation_is_not_marked_successful_or_run_twice_in_one_day(integration):
    api, state, sync = integration
    api.source["item"]["consentExpiresAt"] = "2000-01-01T00:00:00Z"
    worker = Worker(sync.settings, state, sync)
    worker.tick()
    worker.tick()
    assert [entry["mode"] for entry in state.sync_history()] == ["sync", "reconcile"]
    assert state.run_time("last_successful_reconciliation") == 0
    assert not api.firefly_writes


def test_pending_and_reviewed_transactions_keep_source_fingerprints(integration):
    api, state, sync = integration
    original = api.source["transaction"]
    api.source["transactions"] = [
        {**original, "status": "PENDING"},
        {**original, "id": "transfer", "operationType": "PIX"},
    ]
    sync.run()
    rows = state.transactions()
    assert rows["purchase"]["status"] == "pending_source"
    assert rows["purchase"]["source_fingerprint"]
    assert rows["transfer"]["status"] == "review"
    assert rows["transfer"]["source_fingerprint"]
    assert not api.firefly_writes


def test_missing_source_id_does_not_block_other_rows_in_account(integration):
    api, state, sync = integration
    original = api.source["transaction"]
    api.source["transactions"] = [{**original, "id": None}, original]
    result = sync.run()
    assert result["invalid_source_rows"] == 1
    assert state.transactions()["purchase"]["firefly_journal_id"] == "journal-1"
