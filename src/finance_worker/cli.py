import json
import logging
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Event
from typing import Annotated

import httpx
import structlog
import typer
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from finance_worker.clients.discord import Discord
from finance_worker.clients.firefly import Firefly
from finance_worker.clients.http import RetryPolicy
from finance_worker.clients.pluggy import Pluggy
from finance_worker.config import Settings
from finance_worker.database import Database
from finance_worker.domain.errors import RemoteError
from finance_worker.domain.transactions import identifier
from finance_worker.repositories.state import State
from finance_worker.services.account_mapping import compatible_account
from finance_worker.services.savings import Savings
from finance_worker.services.savings_discovery import discover_products
from finance_worker.services.synchronization import RUN_ISSUES, Mode, Synchronizer
from finance_worker.workers.worker import Worker

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
accounts = typer.Typer(no_args_is_help=True)
transactions = typer.Typer(no_args_is_help=True)
app.add_typer(accounts, name="accounts")
app.add_typer(transactions, name="transactions")

counterparties = typer.Typer(no_args_is_help=True)
aliases = typer.Typer(no_args_is_help=True)
savings = typer.Typer(no_args_is_help=True)
piggy_banks = typer.Typer(no_args_is_help=True)
app.add_typer(counterparties, name="counterparties")
counterparties.add_typer(aliases, name="alias")
app.add_typer(savings, name="savings")
app.add_typer(piggy_banks, name="piggy-banks")

DryRun = Annotated[bool, typer.Option(help="Preview remote and local changes without writing.")]
Limit = Annotated[int, typer.Option(min=1, max=1000)]


def configure_logs(settings: Settings) -> None:
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).disabled = True
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.add_log_level,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, settings.log_level)),
        cache_logger_on_first_use=False,
    )


def database(settings: Settings, *, require_ready: bool = True) -> Database:
    db = Database(settings.database_url)
    if require_ready and not db.ready():
        typer.echo(
            "Database is unavailable or migration is pending. Run finance-worker migrate.", err=True
        )
        raise typer.Exit(1)
    return db


def output(value: object) -> None:
    typer.echo(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def parse_date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise typer.BadParameter("Expected a date in YYYY-MM-DD format")


@contextmanager
def service(
    settings: Settings,
    db: Database,
    *,
    stop: Callable[[], bool] | None = None,
    wait: Callable[[float], bool] | None = None,
    require_pluggy: bool = True,
    require_firefly: bool = True,
) -> Iterator[Synchronizer]:
    if require_pluggy:
        settings.require_pluggy()
    if require_firefly:
        settings.require_firefly()
    configure_logs(settings)
    attempts = settings.max_retry_attempts
    base = settings.retry_base_delay_seconds
    cap = settings.retry_max_delay_seconds
    retry = RetryPolicy(attempts, base, cap, wait) if wait else RetryPolicy(attempts, base, cap)
    with httpx.Client(
        timeout=httpx.Timeout(20, connect=5), follow_redirects=False, trust_env=False
    ) as http:
        yield Synchronizer(
            settings,
            State(db),
            Pluggy(
                http,
                settings.pluggy_client_id,
                settings.pluggy_client_secret.get_secret_value(),
                retry,
            ),
            Firefly(
                http,
                settings.firefly_base_url,
                settings.firefly_access_token.get_secret_value(),
                retry,
            ),
            Discord(http, settings.discord_webhook_url.get_secret_value()),
            stop=stop,
        )


@app.command()
def migrate() -> None:
    """Create or upgrade the local operational database."""
    settings = Settings()
    database(settings, require_ready=False).migrate()
    output({"database": "migrated"})


def execute_sync(
    mode: Mode,
    dry_run: bool,
    item_id: str | None = None,
    since: date | None = None,
) -> None:
    settings = Settings()
    with service(settings, database(settings)) as sync:
        result = sync.run(mode=mode, dry_run=dry_run, item_id=item_id, since=since)
    output(result)
    if any(result.get(key, 0) for key in RUN_ISSUES):
        raise typer.Exit(1)


@app.command()
def bootstrap(
    dry_run: DryRun = False,
    item_id: Annotated[str | None, typer.Option(help="Import one configured Pluggy item.")] = None,
    since: Annotated[str | None, typer.Option("--from", help="First local date to import.")] = None,
) -> None:
    """Import available history and recover existing transaction links."""
    execute_sync("bootstrap", dry_run, item_id, parse_date(since))


@app.command()
def sync(dry_run: DryRun = False) -> None:
    """Poll once and synchronize new or changed transactions."""
    execute_sync("sync", dry_run)


@app.command()
def reconcile(dry_run: DryRun = False) -> None:
    """Reconcile source history and verify previously linked Firefly III records."""
    execute_sync("reconcile", dry_run)


@app.command()
def run() -> None:
    """Migrate the database and poll immediately, then at the configured interval."""
    settings = Settings()
    settings.require_pluggy()
    settings.require_firefly()
    db = database(settings, require_ready=False)
    stop = Event()

    def shutdown(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    db.migrate()
    with service(settings, db, stop=stop.is_set, wait=stop.wait) as sync:
        Worker(settings, sync.state, sync).run(stop)


@app.command()
def doctor() -> None:
    """Check database migrations, API access, consent, mappings, and Discord settings."""
    settings = Settings()
    db = database(settings, require_ready=False)
    report: dict[str, object] = {}
    failures = False
    ready = False
    try:
        ready = db.ready()
        report["database"] = "connected" if db.path.is_file() else "missing"
        report["migrations"] = "current" if ready else "run finance-worker migrate"
        failures |= not ready
    except SQLAlchemyError:
        report["database"] = "unavailable"
        report["migrations"] = "unverified"
        failures = True
    with service(settings, db, require_pluggy=False, require_firefly=False) as sync:
        try:
            settings.require_firefly()
            sync.firefly.verify()
            report["firefly"] = "authenticated"
        except (ValueError, RemoteError):
            report["firefly"] = "check base URL and access token"
            failures = True
        try:
            settings.require_pluggy()
            sync.pluggy.authenticate()
            report["pluggy"] = "authenticated"
        except (ValueError, RemoteError):
            report["pluggy"] = "check client credentials and configured items"
            failures = True
        check_mappings = ready and report["firefly"] == "authenticated"
        configured = sync.state.mappings() if check_mappings else {}
        item_report = {}
        if report["pluggy"] == "authenticated":
            for item in settings.item_ids:
                try:
                    health, record = sync.check_item(item, dry_run=True)
                    result = {
                        "status": health,
                        "consent_expires_at": (record or {}).get("consentExpiresAt"),
                    }
                    failures |= health != "authorized"
                    if health == "authorized":
                        found = sync.pluggy.accounts(item)
                        failures |= not found
                        result["accounts"] = len(found)
                        if check_mappings:
                            invalid = []
                            for account in found:
                                rule = configured.get(account["id"])
                                target = (
                                    sync.firefly.account(rule["firefly_account_id"])
                                    if rule
                                    else None
                                )
                                if (
                                    not rule
                                    or rule["item_id"] != item
                                    or not compatible_account(account, target)
                                ):
                                    invalid.append(account["id"])
                            result["unmapped_or_invalid_accounts"] = invalid
                            failures |= bool(invalid)
                    item_report[item] = result
                except RemoteError:
                    item_report[item] = {"status": "read_failed"}
                    failures = True
        report["items"] = item_report
        report["discord"] = (
            "configured (URL validated)"
            if settings.discord_webhook_url.get_secret_value()
            else "disabled"
        )
    output(report)
    if failures:
        raise typer.Exit(1)


@app.command()
def status() -> None:
    """Show synchronization history, transaction failures, and connection health."""
    settings = Settings()
    state = State(database(settings))
    stats = state.rows("""
        SELECT COUNT(DISTINCT firefly_journal_id) AS imported_transactions,
            COALESCE(SUM(updated_count), 0) AS transaction_updates,
            COUNT(CASE WHEN updated_count>0 THEN 1 END) AS updated_transactions,
            COUNT(CASE WHEN review_reason IS NOT NULL THEN 1 END) AS requiring_review
        FROM transaction_mapping
    """)[0]
    last = state.run_time("last_successful_reconciliation")
    health = {row["item_id"]: row for row in state.rows("SELECT * FROM connection_health")}
    output(
        {
            "sync_interval_minutes": settings.sync_interval_minutes,
            "recent_runs": state.sync_history(),
            "failed_transactions": state.rows("SELECT COUNT(*) AS n FROM transaction_failure")[0][
                "n"
            ],
            "unverified_legacy_receipts": state.db.legacy_pending(),
            **stats,
            "last_successful_reconciliation": datetime.fromtimestamp(last, UTC).isoformat()
            if last
            else None,
            "connections": [
                {**health.get(item, {"item_id": item, "status": "unchecked"}), "configured": True}
                for item in settings.item_ids
            ]
            + [
                {**row, "configured": False}
                for item, row in health.items()
                if item not in settings.item_ids
            ],
        }
    )


@accounts.command()
def discover() -> None:
    """List account IDs and types on authorized configured Pluggy items."""
    settings = Settings()
    with service(settings, database(settings, require_ready=False), require_firefly=False) as sync:
        output(
            [
                {key: row.get(key) for key in ("id", "itemId", "type", "subtype", "currencyCode")}
                for row in sync.discover(settings.item_ids)
            ]
        )


@accounts.command("firefly")
def list_firefly_accounts() -> None:
    """List existing Firefly III accounts and account IDs."""
    settings = Settings()
    with service(settings, database(settings, require_ready=False), require_pluggy=False) as sync:
        output(
            [
                {
                    "id": row["id"],
                    **{
                        key: row["attributes"].get(key)
                        for key in ("name", "type", "account_role", "currency_code", "active")
                    },
                }
                for row in sync.firefly.accounts()
            ]
        )


@accounts.command("create")
def create_account(
    payload_file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
) -> None:
    """Explicitly create one Firefly III account from an AccountStore JSON file."""
    settings = Settings()
    payload = json.loads(payload_file.read_bytes())
    if not isinstance(payload, dict):
        raise typer.BadParameter("Expected a Firefly III AccountStore JSON object")
    with service(settings, database(settings, require_ready=False), require_pluggy=False) as sync:
        created = sync.firefly.create_account(payload)
        output({"firefly_account_id": created["id"]})


@accounts.command()
def mappings() -> None:
    """List the active persisted account mappings."""
    output(list(State(database(Settings())).mappings().values()))


@accounts.command("map")
def map_account(
    pluggy_account_id: Annotated[str, typer.Option()],
    firefly_account_id: Annotated[str, typer.Option()],
    since: Annotated[
        str | None, typer.Option("--from", help="Required cutoff for a replacement source.")
    ] = None,
) -> None:
    """Create a local account mapping. Existing Firefly III records are untouched."""
    settings = Settings()
    db = database(settings)
    source_id, target_id = identifier(pluggy_account_id), identifier(firefly_account_id)
    parsed_date = parse_date(since)
    with db.sync_lock(), service(settings, db) as sync:
        source = next(
            (row for row in sync.discover(settings.item_ids) if row["id"] == source_id), None
        )
        target = sync.firefly.account(target_id)
        if not source or not compatible_account(source, target):
            raise typer.BadParameter(
                "Account unavailable or target type, role, or currency incompatible"
            )
        sync.state.map_account(
            source_id, source["itemId"], target_id, parsed_date.isoformat() if parsed_date else None
        )
    output({"pluggy_account_id": source_id, "firefly_account_id": target_id})


@accounts.command("unmap")
def unmap_account(pluggy_account_id: Annotated[str, typer.Option()]) -> None:
    """Deactivate a local mapping and retain previously synchronized transaction links."""
    db = database(Settings())
    with db.sync_lock():
        changed = State(db).unmap_account(identifier(pluggy_account_id))
    if not changed:
        raise typer.BadParameter("No active mapping for this account")
    output({"status": "unmapped"})


@transactions.command("failed")
def failed(limit: Limit = 100) -> None:
    """List durable transaction failures and their next eligible retry time."""
    output(State(database(Settings())).failures(limit=limit))


@transactions.command("pending-review")
def pending_review(limit: Limit = 100) -> None:
    """List source IDs and reasons for transactions needing review."""
    output(State(database(Settings())).reviews(limit))


@transactions.command("retry")
def retry(
    transaction_id: str | None = None,
    dry_run: DryRun = False,
    confirm_absent: Annotated[
        bool, typer.Option(help="Confirm an ambiguous create never committed in Firefly III.")
    ] = False,
) -> None:
    """Retry one source transaction or all outstanding failures from a fresh source read."""
    key = identifier(transaction_id) if transaction_id else None
    if confirm_absent and (not key or dry_run):
        raise typer.BadParameter("--confirm-absent requires a transaction ID and a writable run")
    settings = Settings()
    db = database(settings)
    with db.sync_lock(), service(settings, db) as sync:
        if confirm_absent:
            if key not in sync.state.intents():
                raise typer.BadParameter("No unresolved create with this canonical source ID")
            aliases = [
                row["provider_transaction_id"]
                for row in sync.state.transactions().values()
                if row["canonical_id"] == key
            ]
            for alias in aliases:
                if sync.firefly.find_external(f"pluggy:{alias}"):
                    raise typer.BadParameter(
                        "A Firefly III journal exists. Retry without --confirm-absent."
                    )
            if key is not None:
                sync.state.release_create(key)
        result = sync.run(mode="retry", dry_run=dry_run, transaction_id=key, locked=True)
    output(result)
    if any(result.get(key, 0) for key in (*RUN_ISSUES, "retry_source_unavailable")):
        raise typer.Exit(1)


@counterparties.command("list")
def counterparties_list() -> None:
    """List persisted expense and revenue account resolutions."""
    state = State(database(Settings()))
    output(
        state.rows("SELECT * FROM counterparty_mapping ORDER BY kind, name_key")
        if state.finance_ready()
        else []
    )


@counterparties.command("aliases")
def counterparties_aliases() -> None:
    """List explicit counterparty aliases."""
    output(State(database(Settings())).counterparty_aliases())


@aliases.command("add")
def alias_add(alias: str, name: str) -> None:
    """Set a local alias for future imports. Existing journals are preserved."""
    db = database(Settings())
    with db.sync_lock():
        state = State(db)
        if not state.finance_ready():
            raise typer.BadParameter("Finish the legacy migration before configuring aliases")
        state.set_counterparty_alias(alias, name)


@aliases.command("remove")
def alias_remove(alias: str) -> None:
    """Remove a local alias for future imports. Existing journals are preserved."""
    db = database(Settings())
    with db.sync_lock():
        state = State(db)
        if not state.finance_ready() or not state.write(
            "DELETE FROM counterparty_alias WHERE alias_key=?",
            (" ".join(alias.split()).casefold(),),
        ):
            raise typer.BadParameter("No such alias")


@savings.command("discover")
def savings_discover(item_id: Annotated[str | None, typer.Option()] = None) -> None:
    """Read Pluggy accounts and investments for authorized configured items."""
    settings = Settings()
    ids = (identifier(item_id),) if item_id else settings.item_ids
    if set(ids) - set(settings.item_ids):
        raise typer.BadParameter("Select a configured Pluggy item")
    with service(settings, database(settings, require_ready=False), require_firefly=False) as sync:
        output(
            [
                discover_products(sync.pluggy, key)
                if health == "authorized"
                else {"item_id": key, "connection_status": health}
                for key in ids
                for health, _ in [sync.check_item(key, dry_run=True)]
            ]
        )


@savings.command("mappings")
def savings_mappings() -> None:
    """List savings mappings, cutovers, and initialization strategies."""
    settings = Settings()
    with service(settings, database(settings), require_pluggy=False, require_firefly=False) as sync:
        output(Savings(sync.state, sync.firefly).mappings())


@savings.command("map")
def savings_map(
    source_account_id: Annotated[str, typer.Option(help="Existing Firefly III checking account.")],
    savings_account_id: Annotated[str, typer.Option(help="Existing Firefly III savings asset.")],
    piggy_bank_id: Annotated[str | None, typer.Option()] = None,
    provider_account_id: Annotated[str | None, typer.Option()] = None,
    provider_investment_id: Annotated[str | None, typer.Option()] = None,
    rules_file: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
    dry_run: DryRun = False,
) -> None:
    """Save a local mapping for explicitly initialized future imports."""
    settings = Settings()
    db = database(settings)
    with (
        db.sync_lock(),
        service(
            settings,
            db,
            require_pluggy=provider_investment_id is not None,
        ) as sync,
    ):
        source_id = identifier(source_account_id)
        target = identifier(savings_account_id)
        account = identifier(provider_account_id) if provider_account_id else None
        investment = identifier(provider_investment_id) if provider_investment_id else None
        sources = sync.state.mappings()
        source = next(
            (row for row in sources.values() if row["firefly_account_id"] == source_id), None
        )
        if source is None or source["item_id"] not in settings.item_ids:
            raise typer.BadParameter("Map the source checking account with accounts map first")
        if account and (
            sources.get(account, {}).get("firefly_account_id") != target
            or sources[account]["item_id"] != source["item_id"]
        ):
            raise typer.BadParameter(
                "Map the separate Pluggy savings account with accounts map first"
            )
        if investment:
            rows = sync.pluggy.investments(source["item_id"])
            if rows is None or not any(row["id"] == investment for row in rows):
                raise typer.BadParameter(
                    "Investment unavailable. Use verified checking movements "
                    "without an investment ID"
                )
        rules = json.loads(rules_file.read_text()) if rules_file else []
        try:
            mapping_id = Savings(sync.state, sync.firefly).add(
                source,
                target,
                identifier(piggy_bank_id) if piggy_bank_id else None,
                account,
                investment,
                rules,
                dry=dry_run,
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    output(
        {
            "id": mapping_id,
            "source_account_id": source_id,
            "savings_account_id": target,
            "piggy_bank_id": piggy_bank_id,
            "dry_run": dry_run,
        }
    )


@savings.command("unmap")
def savings_unmap(mapping_id: Annotated[int, typer.Option(min=1)]) -> None:
    """Deactivate future savings imports and retain all historical records."""
    db = database(Settings())
    with db.sync_lock():
        state = State(db)
        if not state.finance_ready() or not state.write(
            "UPDATE savings_mapping SET active=0, updated_at=? WHERE id=? AND active=1",
            (datetime.now(UTC).timestamp(), mapping_id),
        ):
            raise typer.BadParameter("No active savings mapping for this ID")


@savings.command("initialize")
def savings_initialize(
    mapping_id: Annotated[int, typer.Option(min=1)],
    start: Annotated[str, typer.Option("--from", help="First date eligible for savings imports.")],
    opening_balance: Annotated[str | None, typer.Option()] = None,
    opening_allocation: Annotated[str | None, typer.Option()] = None,
    dry_run: DryRun = False,
    confirm: Annotated[
        bool, typer.Option(help="Confirm the preview and save the local cutover.")
    ] = False,
) -> None:
    """Verify a Firefly III opening state or empty history and set the local cutover."""
    if not dry_run and not confirm:
        raise typer.BadParameter("Run with --dry-run first, then pass --confirm")
    parsed = parse_date(start)
    if parsed is None:
        raise typer.BadParameter("A start date is required")
    settings = Settings()
    db = database(settings)
    with db.sync_lock(), service(settings, db, require_pluggy=False) as sync:
        try:
            result = Savings(sync.state, sync.firefly).initialize(
                mapping_id, parsed.isoformat(), opening_balance, opening_allocation, dry=dry_run
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    output({**result, "dry_run": dry_run})


@piggy_banks.command("list")
def piggy_banks_list() -> None:
    """Read existing Firefly III Piggy Banks."""
    settings = Settings()
    with service(settings, database(settings, require_ready=False), require_pluggy=False) as sync:
        output(list(sync.firefly.piggy_banks()))


@piggy_banks.command("status")
def piggy_banks_status(piggy_bank_id: Annotated[str | None, typer.Option()] = None) -> None:
    """Show current goal allocations and the worker's last event verification."""
    settings = Settings()
    with service(settings, database(settings), require_pluggy=False) as sync:
        worker = Savings(sync.state, sync.firefly)
        goals = (
            [sync.firefly.piggy_bank(identifier(piggy_bank_id))]
            if piggy_bank_id
            else list(sync.firefly.piggy_banks())
        )
        output(
            {
                "piggy_banks": goals,
                "movements": [
                    row
                    for row in worker.movements()
                    if row["piggy_bank_id"]
                    and (not piggy_bank_id or row["piggy_bank_id"] == piggy_bank_id)
                ],
            }
        )


def main() -> None:
    try:
        app()
    except ValidationError as exc:
        fields = ", ".join(
            ".".join(str(part) for part in err["loc"]).upper()
            for err in exc.errors(include_input=False, include_context=False)
        )
        typer.echo(f"Invalid configuration fields ({fields})", err=True)
        raise SystemExit(1) from None
    except RemoteError as exc:
        typer.echo(str(exc), err=True)
        raise SystemExit(1) from None
    except (ValueError, OSError, SQLAlchemyError):
        typer.echo(
            "Operation failed. Check configuration, account mappings, and database permissions.",
            err=True,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
