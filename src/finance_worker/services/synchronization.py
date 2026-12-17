import json
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from time import monotonic, time
from typing import Literal
from zoneinfo import ZoneInfo

import structlog

from finance_worker.clients.discord import Discord
from finance_worker.clients.firefly import Firefly
from finance_worker.clients.http import backoff
from finance_worker.clients.pluggy import Pluggy
from finance_worker.config import Settings
from finance_worker.domain.errors import RemoteError
from finance_worker.domain.transactions import Record, Transaction, identifier, mapping, normalize
from finance_worker.domain.transfers import (
    match_transfers,
    proven_external,
    unmatched_salary_credit,
)
from finance_worker.repositories.state import State
from finance_worker.services.account_mapping import (
    ASSETS,
    LIABILITIES,
    compatible_account,
    item_health,
    target_type,
)
from finance_worker.services.counterparties import Counterparties
from finance_worker.services.journals import Journals
from finance_worker.services.savings import Savings, SavingsMatch, amount

logger = structlog.get_logger()
ATTENTION = {"authorization_expired", "manual_action", "missing_or_inactive"}
Mode = Literal["bootstrap", "sync", "reconcile", "retry"]
RUN_ISSUES = (
    "blocked_items",
    "failed_items",
    "invalid_mappings",
    "missing_mapped_accounts",
    "failures",
    "deferred_failures",
    "failed_transactions_outside_history",
    "retry_source_unavailable",
    "invalid_source_rows",
    "failed_piggy_verification",
    "failed_savings_verification",
    "missing_savings_transfer",
    "missing_piggy_allocation",
    "duplicate_piggy_contributions",
    "piggy_amount_mismatch",
    "invalid_savings_mappings",
    "savings_balance_discrepancies",
    "missing_counterparty_accounts",
    "duplicate_counterparty_mappings",
)


@dataclass
class Snapshot:
    accounts: dict[str, Record] = field(default_factory=dict)
    targets: dict[str, Record] = field(default_factory=dict)
    complete: set[str] = field(default_factory=set)
    target_errors: dict[str, RemoteError] = field(default_factory=dict)
    read_accounts: set[str] = field(default_factory=set)

    @property
    def ids(self) -> dict[str, str]:
        return {key: value["id"] for key, value in self.targets.items()}


class Synchronizer:
    def __init__(
        self,
        settings: Settings,
        state: State,
        pluggy: Pluggy,
        firefly: Firefly,
        discord: Discord | None = None,
        stop: Callable[[], bool] | None = None,
    ):
        self.settings = settings
        self.state = state
        self.pluggy = pluggy
        self.firefly = firefly
        self.discord = discord
        self.zone = ZoneInfo(settings.timezone)
        self.stop = stop or (lambda: False)

    def notice(self, key: str, message: str, *, silence: float = 86400) -> bool:
        if self.discord is None or not self.discord.url:
            return True
        if not self.state.reserve_notice(key, time(), silence):
            return True
        if self.discord.send(message):
            return True
        self.state.write("DELETE FROM notification WHERE key=?", (key,))
        return False

    def check_item(self, item_id: str, *, dry_run: bool = False) -> tuple[str, Record | None]:
        item = self.pluggy.item(item_id)
        if item is not None and item.get("id") != item_id:
            raise RemoteError("Pluggy", "validate item ownership")
        health = item_health(item)
        if not dry_run:
            record = item or {}
            expiration = record.get("consentExpiresAt")
            synced = record.get("lastUpdatedAt") if health == "authorized" else None
            self.state.health(
                item_id,
                health,
                expiration if isinstance(expiration, str) else None,
                synced if isinstance(synced, str) else None,
            )
            if health in ATTENTION:
                self.notice(
                    f"item:{item_id}:{health}",
                    f"MeuPluggy connection needs attention ({health}). Check MeuPluggy.",
                )
        return health, item

    def discover(self, item_ids: tuple[str, ...]) -> Iterator[Record]:
        for item_id in item_ids:
            health, _ = self.check_item(item_id, dry_run=True)
            if health != "authorized":
                logger.warning("connection", item_id=item_id, operation="discover", outcome=health)
                continue
            yield from self.pluggy.accounts(item_id)

    def run(
        self,
        *,
        mode: Mode = "sync",
        dry_run: bool = False,
        item_id: str | None = None,
        since: date | None = None,
        transaction_id: str | None = None,
        transaction_ids: frozenset[str] | None = None,
        locked: bool = False,
    ) -> dict[str, int]:
        if item_id is not None and item_id not in self.settings.item_ids:
            raise ValueError("Select an item configured in PLUGGY_ITEM_IDS")
        if transaction_id is not None:
            if transaction_ids is not None:
                raise ValueError("Provide one transaction ID or a set of IDs")
            transaction_ids = frozenset({transaction_id})
        if locked:
            return self._run(mode, dry_run, item_id, since, transaction_ids)
        with self.state.db.sync_lock():
            return self._run(mode, dry_run, item_id, since, transaction_ids)

    def _run(
        self,
        mode: Mode,
        dry: bool,
        item_id: str | None,
        since: date | None,
        transaction_ids: frozenset[str] | None,
    ) -> dict[str, int]:
        started = monotonic()
        summary: Counter[str] = Counter()
        run_id = None
        if not dry:
            self.state.interrupt_runs()
            run_id = self.state.start_run(mode, item_id)
            if mode == "reconcile" and item_id is None and since is None:
                self.state.set_run_time("last_reconciliation_attempt", time())
        try:
            self._synchronize(mode, dry, item_id, since, transaction_ids, summary)
        except RemoteError as error:
            if run_id is not None:
                self.state.finish_run(run_id, "failed", dict(summary), str(error))
                self.notice(
                    "sync_service_unavailable",
                    "Finance synchronization could not reach a configured service.",
                )
            raise
        outcome = (
            "interrupted"
            if self.stop()
            else ("partial" if any(summary[key] for key in RUN_ISSUES) else "completed")
        )
        if run_id is not None:
            self.state.finish_run(run_id, outcome, dict(summary))
            if mode != "sync" or any(summary[key] for key in ("imported", "updated", "recovered")):
                description = (
                    f"Finance {mode} {outcome}. Imported {summary['imported']}, "
                    f"updated {summary['updated']}, requiring review {summary['review']}, "
                    f"unmapped accounts {summary['unmapped_accounts']}, "
                    f"failures {summary['failures']}."
                )
                self.notice(f"summary:{description}", description, silence=3600)
        logger.info(
            "synchronization",
            operation=mode,
            run_id=run_id,
            item_id=item_id,
            outcome=outcome,
            dry_run=dry,
            duration_ms=round((monotonic() - started) * 1000),
            counts=dict(summary),
        )
        return dict(summary)

    def _synchronize(
        self,
        mode: Mode,
        dry: bool,
        item_id: str | None,
        since: date | None,
        transaction_ids: frozenset[str] | None,
        summary: Counter[str],
    ) -> None:
        self.pluggy.authenticate()
        rules = self.state.mappings()
        if not rules:
            self.firefly.verify()
        snapshot = self._snapshot(summary, dry, rules)
        rows = self._history(snapshot, summary, dry, rules)
        failures = {row["transaction_id"]: row for row in self.state.failures()}
        requested = set(transaction_ids) if transaction_ids is not None else None
        if mode == "retry":
            requested = set(failures) if requested is None else requested
            selected = requested & set(rows)
        else:
            selected = {
                tx.external_id
                for tx in rows.values()
                if (item_id is None or snapshot.accounts[tx.account_id]["itemId"] == item_id)
                and (since is None or tx.date.date() >= since)
            }
        savings = Savings(self.state, self.firefly)
        self._apply(snapshot, rows, selected, summary, dry, failures, mode, savings)
        if mode == "reconcile":
            self._audit_unseen(set(rows), summary, dry)
        recovered = set()
        if item_id is None and since is None:
            recovered = self._recover_unseen(set(rows), requested, summary, dry)
        if not self.stop():
            savings.audit(summary, dry=dry, full=mode == "reconcile")
        unresolved = set(failures) - set(rows) - recovered
        if mode == "retry" and requested is not None:
            summary["retry_source_unavailable"] = len(requested - selected - recovered)
        elif unresolved:
            summary["failed_transactions_outside_history"] = len(unresolved)
            snapshot.complete.difference_update(failures[key]["item_id"] for key in unresolved)
        if dry or self.stop():
            return
        if mode != "retry" and since is None:
            processed = {
                snapshot.accounts[account_id]["itemId"] for account_id in snapshot.read_accounts
            }
            for completed_item in snapshot.complete & processed:
                if item_id is None or item_id == completed_item:
                    self.state.item_synchronized(completed_item, time())
        if mode == "reconcile" and item_id is None and since is None:
            if self.state.db.legacy_pending():
                confirmed: dict[str, set[str]] = {
                    account_id: set()
                    for account_id in snapshot.read_accounts
                    if not rules[account_id]["since"]
                }
                updated_local = self.state.transactions()
                for tx in rows.values():
                    known = updated_local.get(tx.external_id)
                    if tx.account_id in confirmed and known and known["status"] == "synced":
                        confirmed[tx.account_id].add(tx.external_id)
                self.state.db.complete_legacy(snapshot.complete, confirmed)
                self.state.set_run_time("legacy_last_checked", time())
            if not any(summary[key] for key in RUN_ISSUES):
                self.state.set_run_time("last_successful_reconciliation", time())

    def _recover_unseen(
        self,
        seen: set[str],
        requested: set[str] | None,
        summary: Counter[str],
        dry: bool,
    ) -> set[str]:
        intents = self.state.intents()
        if not intents:
            return set()
        groups: dict[str, set[str]] = {key: set() for key in intents}
        for tx_id, row in self.state.transactions().items():
            canonical = row["canonical_id"]
            if canonical in groups:
                groups[canonical].add(tx_id)
        recovered = set()
        for canonical, aliases in groups.items():
            if self.stop():
                break
            if not aliases or seen & aliases or (requested is not None and not requested & aliases):
                continue
            try:
                matches = self.firefly.find_external(f"pluggy:{canonical}")
            except RemoteError:
                summary["failures"] += 1
                continue
            if len(matches) == 1 and matches[0].split_count == 1:
                if not dry:
                    self.state.recover_create(canonical, matches[0])
                summary["would_recover" if dry else "recovered"] += 1
                recovered.update(aliases)
        return recovered

    def _audit_unseen(self, seen: set[str], summary: Counter[str], dry: bool) -> None:
        review = self._reviewer(summary, dry)
        groups: dict[str, set[tuple[str, str]]] = {}
        for tx_id, row in self.state.transactions().items():
            if self.stop():
                return
            group_id = row["firefly_group_id"]
            if tx_id in seen or not group_id or row["status"] == "deleted":
                continue
            try:
                if group_id not in groups:
                    groups[group_id] = {
                        (journal.journal_id, str(journal.fields.get("external_id")))
                        for journal in self.firefly.transaction(group_id)
                    }
            except RemoteError:
                summary["failures"] += 1
                return
            expected = (row["firefly_journal_id"], f"pluggy:{row['canonical_id']}")
            if expected not in groups[group_id]:
                review(
                    tx_id,
                    row["provider_account_id"],
                    "mapped_firefly_journal_missing_or_external_id_changed",
                )

    def _snapshot(
        self,
        summary: Counter[str],
        dry: bool,
        configured: dict[str, Record],
    ) -> Snapshot:
        snapshot = Snapshot()
        for item_id in self.settings.item_ids:
            if self.stop():
                break
            try:
                health, _ = self.check_item(item_id, dry_run=dry)
                if health != "authorized":
                    summary["blocked_items"] += 1
                    continue
                accounts = self.pluggy.accounts(item_id)
            except RemoteError as error:
                summary["failed_items"] += 1
                if not dry:
                    self.state.health(item_id, "read_failed")
                    self.notice(
                        f"item:{item_id}:read_failed",
                        "Could not read a configured connection. Check service status.",
                    )
                logger.warning(
                    "connection",
                    operation="discover",
                    item_id=item_id,
                    outcome="read_failed",
                    status_code=error.status,
                )
                continue
            if not accounts:
                summary["blocked_items"] += 1
                if not dry:
                    self.state.health(item_id, "no_accounts_returned")
                    self.notice(
                        f"item:{item_id}:empty",
                        "MeuPluggy returned no accounts. Check connection authorization.",
                    )
                continue
            snapshot.complete.add(item_id)
            for account in accounts:
                if self.stop():
                    break
                account_id = identifier(account["id"])
                snapshot.accounts[account_id] = account
                config = configured.get(account_id)
                if config is None:
                    summary["unmapped_accounts"] += 1
                    logger.warning(
                        "account",
                        operation="mapping",
                        item_id=item_id,
                        account_id=account_id,
                        outcome="unmapped",
                    )
                    if not dry:
                        self.notice(
                            f"account:{account_id}:unmapped",
                            "An available MeuPluggy account has no Firefly III mapping.",
                        )
                    continue
                target_id = config["firefly_account_id"]
                try:
                    target = self.firefly.account(target_id)
                except RemoteError as error:
                    snapshot.target_errors[account_id] = error
                    snapshot.complete.discard(item_id)
                    summary["failed_items"] += 1
                    if not dry:
                        self.notice(
                            "firefly_accounts_unavailable",
                            "Firefly III account lookup failed. The worker will retry.",
                        )
                    continue
                if (
                    config["item_id"] == item_id
                    and target is not None
                    and target.get("id") == target_id
                    and compatible_account(account, target)
                ):
                    snapshot.targets[account_id] = target
                else:
                    snapshot.complete.discard(item_id)
                    summary["invalid_mappings"] += 1
                    logger.warning(
                        "account",
                        operation="mapping",
                        item_id=item_id,
                        account_id=account_id,
                        outcome="invalid",
                    )
                    if not dry:
                        self.notice(
                            f"account:{account_id}:invalid",
                            "A Firefly III account mapping needs correction.",
                        )
        discovered_items = {account["itemId"] for account in snapshot.accounts.values()}
        for account_id, rule in configured.items():
            if rule["item_id"] not in self.settings.item_ids or (
                rule["item_id"] in discovered_items and account_id not in snapshot.accounts
            ):
                snapshot.complete.discard(rule["item_id"])
                summary["missing_mapped_accounts"] += 1
                if not dry:
                    self.notice(
                        f"account:{account_id}:missing",
                        "A mapped MeuPluggy account is missing. Check connection and mappings.",
                    )
        return snapshot

    def _history(
        self,
        snapshot: Snapshot,
        summary: Counter[str],
        dry: bool,
        rules: dict[str, Record],
    ) -> dict[str, Transaction]:
        result: dict[str, Transaction] = {}
        review = self._reviewer(summary, dry)
        for account_id in sorted(snapshot.targets.keys() | snapshot.target_errors.keys()):
            if self.stop():
                break
            row = rules[account_id]
            cutoff = date.fromisoformat(row["since"]) if row["since"] else None
            try:
                records = list(
                    self.pluggy.transactions(
                        account_id,
                        cutoff - timedelta(days=1) if cutoff else None,
                    )
                )
                if not records:
                    summary["empty_histories"] += 1
                account_rows: dict[str, Transaction] = {}
                for raw in records:
                    try:
                        tx_id = identifier(raw.get("id"))
                    except ValueError:
                        summary["invalid_source_rows"] += 1
                        snapshot.complete.discard(row["item_id"])
                        logger.warning(
                            "source_history",
                            operation="normalize",
                            account_id=account_id,
                            item_id=row["item_id"],
                            outcome="invalid_source_identifier",
                        )
                        continue
                    tx = self._normalize(tx_id, raw, snapshot.accounts[account_id], review)
                    if tx is not None and (cutoff is None or tx.date.date() >= cutoff):
                        if (
                            tx.external_id in result
                            and result[tx.external_id].account_id != account_id
                        ):
                            raise RemoteError(
                                "Pluggy", "verify transaction ownership across accounts"
                            )
                        account_rows[tx.external_id] = tx
                result.update(account_rows)
                snapshot.read_accounts.add(account_id)
            except RemoteError as error:
                summary["failed_items"] += 1
                snapshot.complete.discard(row["item_id"])
                if not dry:
                    self.state.health(row["item_id"], "transaction_read_failed")
                    self.notice(
                        f"account:{account_id}:read_failed",
                        "A MeuPluggy transaction history could not be read. The worker will retry.",
                    )
                logger.warning(
                    "source_history",
                    operation="fetch_transactions",
                    account_id=account_id,
                    item_id=row["item_id"],
                    outcome="read_failed",
                    status_code=error.status,
                )
        return result

    def _normalize(
        self,
        tx_id: str,
        raw: Record,
        account: Record,
        review: Callable[[str, str, str], None],
    ) -> Transaction | None:
        try:
            return normalize(raw, account, self.zone)
        except (ValueError, TypeError, OverflowError):
            review(tx_id, identifier(account.get("id")), "invalid_source_data")
            return None

    def _reviewer(
        self,
        summary: Counter[str],
        dry: bool,
        rows: dict[str, Transaction] | None = None,
    ) -> Callable[[str, str, str], None]:
        def review(tx_id: str, account_id: str, reason: str) -> None:
            summary["review"] += 1
            logger.warning(
                "transaction",
                operation="classify",
                outcome=reason,
                transaction_id=tx_id,
                account_id=account_id,
            )
            if not dry:
                tx = rows.get(tx_id) if rows is not None else None
                self.state.record_source_status(
                    tx_id,
                    account_id,
                    reason,
                    fingerprint=tx.fingerprint if tx else None,
                )
                self.notice(
                    f"review:{account_id}:{reason}",
                    f"Transactions require review ({reason}). Run transactions pending-review.",
                )

        return review

    def _apply(
        self,
        snapshot: Snapshot,
        rows: dict[str, Transaction],
        selected: set[str],
        summary: Counter[str],
        dry: bool,
        failures: dict[str, Record],
        mode: Mode,
        savings: Savings,
    ) -> None:
        review = self._reviewer(summary, dry, rows)
        counterparts = Counterparties(self.state, self.firefly)
        approvals = self.state.expense_approvals()
        journals = Journals(
            self.firefly,
            self.state,
            summary,
            review,
            dry_run=dry,
            verify_existing=mode != "sync",
            on_create=counterparts.remember,
        )
        products = savings.mappings()
        configured = self.state.mappings() if products else {}
        usable = {}
        investment_snapshots: dict[str, list[Record] | None] = {}
        balance_checks: list[tuple[Record, object]] = []
        for product in products:
            if not product["active"]:
                if mode == "reconcile":
                    summary["inactive_savings_mappings"] += 1
                continue
            source = product["source_provider_account_id"]
            account = product["provider_account_id"]
            target = product["savings_firefly_account_id"]
            if (
                snapshot.ids.get(source) != product["source_firefly_account_id"]
                or configured.get(source, {}).get("item_id") != product["provider_item_id"]
                or any(
                    key != account and rule["firefly_account_id"] == target
                    for key, rule in configured.items()
                )
                or (
                    account
                    and (
                        snapshot.ids.get(account) != target
                        or configured.get(account, {}).get("item_id") != product["provider_item_id"]
                    )
                )
            ):
                summary["invalid_savings_mappings"] += 1
                continue
            try:
                attrs, _ = savings.targets(product)
            except (RemoteError, ValueError):
                summary["invalid_savings_mappings"] += 1
                continue
            usable[product["id"]] = attrs
            if mode != "reconcile":
                continue
            if account:
                balance_checks.append((product, snapshot.accounts[account].get("balance")))
            elif investment := product["provider_investment_id"]:
                item = product["provider_item_id"]
                try:
                    if item not in investment_snapshots:
                        investment_snapshots[item] = self.pluggy.investments(item)
                except RemoteError:
                    investment_snapshots[item] = None
                position = next(
                    (row for row in investment_snapshots[item] or [] if row["id"] == investment),
                    None,
                )
                if position is None or position.get("currencyCode") != attrs.get("currency_code"):
                    summary["investment_balance_unavailable"] += 1
                else:
                    balance_checks.append((product, position.get("balance")))
            else:
                summary["savings_source_balance_unavailable"] += 1
        candidates = [
            tx
            for tx in rows.values()
            if tx.account_id in snapshot.targets
            and tx.currency == snapshot.accounts[tx.account_id].get("currencyCode")
            and self._fits_currency(tx, snapshot.targets[tx.account_id])
        ]
        peers = match_transfers(candidates, snapshot.accounts, snapshot.ids)
        incomplete = any(
            summary[key]
            for key in (
                "blocked_items",
                "failed_items",
                "invalid_mappings",
                "missing_mapped_accounts",
            )
        )
        handled: set[str] = set()
        prior_savings = {row["canonical_id"]: row for row in savings.movements()}
        for tx_id in sorted(selected, key=lambda key: (rows[key].date, key)):
            if tx_id in handled or self.stop():
                continue
            tx = rows[tx_id]
            peer_id = peers.get(tx_id)
            peer = rows[peer_id] if peer_id else None
            parts = [tx, peer] if peer else [tx]
            handled.update(part.external_id for part in parts)
            item_ids = {snapshot.accounts[part.account_id]["itemId"] for part in parts}
            if (
                mode != "retry"
                and not dry
                and any(
                    failures.get(part.external_id, {}).get("retry_at", 0) > time() for part in parts
                )
            ):
                summary["deferred_failures"] += 1
                snapshot.complete.difference_update(item_ids)
                continue
            started = monotonic()
            try:
                if error := snapshot.target_errors.get(tx.account_id):
                    raise error
                if peer is not None and incomplete and journals.needs_pair_verification(tx, peer):
                    for part in parts:
                        review(part.external_id, part.account_id, "incomplete_transfer_snapshot")
                    snapshot.complete.difference_update(item_ids)
                    continue
                matches = savings.classify(products, tx, peer)
                if len(matches) > 1:
                    for part in parts:
                        review(part.external_id, part.account_id, "ambiguous_savings_movement")
                    continue
                if matches and all(part.status == "POSTED" for part in parts):
                    match = matches[0]
                    self._apply_savings(
                        tx,
                        peer,
                        match,
                        usable.get(match.product["id"]),
                        savings,
                        journals,
                        counterparts,
                    )
                elif (
                    tx.status == "POSTED"
                    and journals.local.get(tx_id, {}).get("canonical_id", tx_id) in prior_savings
                ):
                    review(tx_id, tx.account_id, "previous_savings_classification_changed")
                elif tx.status == "POSTED" and any(
                    tx.account_id == product["provider_account_id"] for product in products
                ):
                    review(tx_id, tx.account_id, "unclassified_savings_account_movement")
                else:
                    self._apply_one(
                        tx,
                        peer,
                        snapshot,
                        candidates,
                        journals,
                        counterparts,
                        incomplete,
                        approvals.get(tx_id) == tx.fingerprint,
                    )
                if not dry:
                    for part in parts:
                        if part.external_id in failures:
                            self.state.clear_failure(part.external_id)
                logger.info(
                    "transaction",
                    operation="synchronize",
                    outcome="evaluated",
                    item_id=snapshot.accounts[tx.account_id]["itemId"],
                    account_id=tx.account_id,
                    transaction_id=tx_id,
                    duration_ms=round((monotonic() - started) * 1000),
                )
            except RemoteError as error:
                summary["failures"] += 1
                snapshot.complete.difference_update(item_ids)
                for part in parts:
                    part_item = snapshot.accounts[part.account_id]["itemId"]
                    if not dry:
                        self._record_transaction_failure(part, part_item, error, failures)
                logger.warning(
                    "transaction",
                    operation="synchronize",
                    outcome="remote_error",
                    transaction_id=tx_id,
                    account_id=tx.account_id,
                    status_code=error.status,
                    duration_ms=round((monotonic() - started) * 1000),
                )

        if mode == "reconcile":
            counterparts.audit(summary)
            for product, balance in balance_checks:
                target = self.firefly.account(product["savings_firefly_account_id"])
                source_balance = amount(balance)
                ledger = amount(mapping((target or {}).get("attributes")).get("current_balance"))
                if source_balance is None or ledger is None:
                    summary["savings_source_balance_unavailable"] += 1
                elif ledger != source_balance:
                    summary["savings_balance_discrepancies"] += 1

    def _apply_savings(
        self,
        tx: Transaction,
        peer: Transaction | None,
        match: SavingsMatch,
        target: Record | None,
        savings: Savings,
        journals: Journals,
        counterparts: Counterparties,
    ) -> None:
        product = match.product
        parts = [tx, peer] if peer else [tx]
        checking = product["source_firefly_account_id"]
        savings_id = product["savings_firefly_account_id"]
        start = product["start_date"]
        provider_savings = product["provider_account_id"]
        provider_source = product["source_provider_account_id"]
        reason = None
        if match.kind == "review":
            reason = "savings_rule_requires_review"
        elif target is None or not start:
            reason = "inactive_invalid_or_uninitialized_savings_mapping"
        elif all(part.date.date().isoformat() < start for part in parts):
            journals.summary["before_savings_cutover"] += 1
            return
        elif any(part.date.date().isoformat() < start for part in parts):
            reason = "savings_transfer_crosses_cutover"
        elif any(part.currency != target.get("currency_code") for part in parts) or not (
            self._fits_currency(tx, {"attributes": target})
        ):
            reason = "savings_currency_mismatch"
        elif match.kind == "income" and (
            peer or (provider_savings and tx.account_id != provider_savings)
        ):
            reason = "investment_income_overlaps_bank_movement"
        elif match.kind != "income" and (
            (
                provider_savings
                and (
                    peer is None
                    or {tx.account_id, peer.account_id} != {provider_source, provider_savings}
                )
            )
            or (not provider_savings and peer)
        ):
            reason = "missing_or_conflicting_savings_transfer_leg"
        if reason:
            for part in parts:
                journals.review(part.external_id, part.account_id, reason)
            return
        if match.kind == "income":
            self._sync_counterparty(tx, savings_id, journals, counterparts)
            return
        out = peer if peer and tx.direction == "in" else tx
        incoming = (tx if out is peer else peer) if peer else None
        source, destination = (
            (checking, savings_id) if match.kind == "contribution" else (savings_id, checking)
        )
        if peer:
            expected_out = provider_source if match.kind == "contribution" else provider_savings
            if out.account_id != expected_out:
                for part in parts:
                    journals.review(part.external_id, part.account_id, "savings_direction_conflict")
                return
        fields = self._fields(out, "transfer", source, destination)
        piggy = product["firefly_piggy_bank_id"]
        if piggy:
            fields["piggy_bank_id"] = int(piggy)
        signed = tx.amount if match.kind == "contribution" else -tx.amount
        reserved = {
            row["canonical_id"]
            for part in parts
            if (row := journals.local.get(part.external_id))
            and (row["firefly_group_id"] or row["canonical_id"] in journals.intents)
        }
        if len(reserved) > 1:
            for part in parts:
                journals.review(
                    part.external_id, part.account_id, "conflicting_savings_transfer_links"
                )
            return
        canonical = next(iter(reserved), out.external_id)
        existing = journals.local.get(canonical, {})
        if (
            existing.get("source_values")
            and any(
                json.loads(existing["source_values"]).get(key) != out.source_values[key]
                for key in ("amount", "date", "direction", "currency")
            )
            and reserved
        ):
            for part in parts:
                journals.review(part.external_id, part.account_id, "savings_source_changed")
            return
        if not journals.dry_run and not savings.reserve(canonical, product, fields, signed):
            for part in parts:
                journals.review(part.external_id, part.account_id, "savings_mapping_changed")
            return
        journals.sync(out, incoming, fields)

    def _record_transaction_failure(
        self,
        tx: Transaction,
        item_id: str,
        error: RemoteError,
        failures: dict[str, Record],
    ) -> None:
        attempts = failures.get(tx.external_id, {}).get("attempts", 0) + 1
        delay = backoff(
            attempts, self.settings.retry_base_delay_seconds, self.settings.retry_max_delay_seconds
        )
        self.state.fail_transaction(
            tx, item_id, str(error), attempts, time() + max(error.retry_after, delay)
        )
        if attempts >= self.settings.max_retry_attempts:
            self.notice(
                f"item:{item_id}:persistent_failures",
                "Transaction synchronization is repeatedly failing. Run transactions failed.",
            )

    def _apply_one(
        self,
        tx: Transaction,
        peer: Transaction | None,
        snapshot: Snapshot,
        candidates: list[Transaction],
        journals: Journals,
        counterparts: Counterparties,
        incomplete: bool,
        approved_expense: bool,
    ) -> None:
        review = journals.review
        account = snapshot.accounts[tx.account_id]
        target = snapshot.targets[tx.account_id]
        if tx.status == "PENDING":
            journals.summary["pending_source"] += 1
            previous = journals.local.get(tx.external_id, {})
            if previous.get("firefly_group_id") or previous.get("canonical_id") in journals.intents:
                review(tx.external_id, tx.account_id, "posted_source_reverted_to_pending")
            elif not journals.dry_run:
                self.state.record_source_status(
                    tx.external_id,
                    tx.account_id,
                    None,
                    status="pending_source",
                    fingerprint=tx.fingerprint,
                )
            return
        if tx.currency != account.get("currencyCode"):
            review(tx.external_id, tx.account_id, "source_currency_differs_from_account")
            return
        if not self._fits_currency(tx, target):
            review(tx.external_id, tx.account_id, "firefly_currency_precision")
            return
        if peer:
            other = snapshot.targets[peer.account_id]
            types = {target_type(target), target_type(other)}
            if not (types <= ASSETS or types <= LIABILITIES):
                for part in (tx, peer):
                    review(part.external_id, part.account_id, "liability_transfer_requires_review")
                return
            out, incoming = (tx, peer) if tx.direction == "out" else (peer, tx)
            journals.sync(
                out,
                incoming,
                self._fields(
                    out,
                    "transfer",
                    snapshot.targets[out.account_id]["id"],
                    snapshot.targets[incoming.account_id]["id"],
                ),
            )
            return

        movement = tx.movement
        if movement in ("card_bill", "unknown") or (
            movement in ("transfer", "bill_candidate")
            and not approved_expense
            and not proven_external(tx, snapshot.accounts)
            and (incomplete or not unmatched_salary_credit(tx, snapshot.accounts, candidates))
        ):
            review(tx.external_id, tx.account_id, "unmatched_or_ambiguous_movement")
            return
        if (
            tx.direction == "out"
            and not approved_expense
            and account.get("type") == "BANK"
            and any(
                other.movement == "card_bill"
                and other.amount == tx.amount
                and other.currency == tx.currency
                and other.status == "POSTED"
                and abs((other.date.date() - tx.date.date()).days) <= 3
                for other in candidates
            )
        ):
            review(tx.external_id, tx.account_id, "possible_card_bill_payment")
            return
        legacy = ""
        if target_type(target) in LIABILITIES:
            legacy = (
                self.settings.firefly_expense_account_id
                if tx.direction == "out"
                else self.settings.firefly_revenue_account_id
            )
        self._sync_counterparty(tx, target["id"], journals, counterparts, legacy)

    def _sync_counterparty(
        self,
        tx: Transaction,
        account_id: str,
        journals: Journals,
        counterparts: Counterparties,
        legacy_id: str = "",
    ) -> None:
        def fields() -> Record:
            credit = tx.direction == "in"
            counterparty = counterparts.resolve(tx, credit=credit, fallback_id=legacy_id)
            if not counterparty:
                return {}
            result = self._fields(
                tx,
                "deposit" if credit else "withdrawal",
                account_id,
                account_id,
            )
            result.pop("source_id" if credit else "destination_id")
            return {**result, **counterparty}

        journals.sync(tx, None, fields)

    @staticmethod
    def _fits_currency(tx: Transaction, target: Record) -> bool:
        precision = mapping(target.get("attributes")).get("currency_decimal_places")
        if not isinstance(precision, int):
            return True
        fractional = format(tx.amount, "f").partition(".")[2].rstrip("0")
        return len(fractional) <= precision

    @staticmethod
    def _fields(tx: Transaction, kind: str, source: str, destination: str) -> Record:
        return {
            "type": kind,
            "amount": format(tx.amount, "f"),
            "currency_code": tx.currency,
            "date": tx.date.isoformat(),
            "description": tx.description.strip()[:1000],
            "source_id": source,
            "destination_id": destination,
        }
