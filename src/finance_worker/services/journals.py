import json
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from finance_worker.clients.firefly import Firefly, Journal
from finance_worker.domain.errors import RemoteError
from finance_worker.domain.transactions import Record, Transaction
from finance_worker.repositories.state import State

Review = Callable[[str, str, str], None]


def same_value(field: str, expected: str, actual: object) -> bool:
    if not isinstance(actual, str):
        return False
    try:
        if field == "amount":
            return Decimal(expected) == Decimal(actual)
        if field == "date":
            return datetime.fromisoformat(expected).astimezone(UTC) == (
                datetime.fromisoformat(actual).astimezone(UTC)
            )
    except (ValueError, InvalidOperation, OverflowError):
        return False
    return expected == actual


class Journals:
    def __init__(
        self,
        firefly: Firefly,
        state: State,
        summary: Counter[str],
        review: Review,
        *,
        dry_run: bool,
        verify_existing: bool = True,
        on_create: Callable[[Journal, Record], None] | None = None,
    ):
        self.firefly = firefly
        self.state = state
        self.summary = summary
        self.review = review
        self.dry_run = dry_run
        self.verify_existing = verify_existing
        self.on_create = on_create
        self.local = state.transactions()
        self.intents = state.intents()

    def _review(self, transactions: list[Transaction], reason: str) -> None:
        for tx in transactions:
            self.review(tx.external_id, tx.account_id, reason)

    def _lookup(self, keys: set[str], known_rows: list[Record]) -> dict[tuple[str, str], Journal]:
        matches = {}
        for group_id in {row["firefly_group_id"] for row in known_rows if row["firefly_group_id"]}:
            for journal in self.firefly.transaction(group_id):
                if journal.fields.get("external_id") in keys:
                    matches[(journal.group_id, journal.journal_id)] = journal
        known_keys = {journal.fields["external_id"] for journal in matches.values()}
        for key in keys - known_keys:
            for journal in self.firefly.find_external(key):
                matches[(journal.group_id, journal.journal_id)] = journal
        return matches

    def needs_pair_verification(self, tx: Transaction, peer: Transaction) -> bool:
        left = self.local.get(tx.external_id, {})
        right = self.local.get(peer.external_id, {})
        return not left.get("firefly_journal_id") or (
            left.get("firefly_journal_id") != right.get("firefly_journal_id")
            or left.get("canonical_id") != right.get("canonical_id")
        )

    def sync(
        self,
        outgoing: Transaction,
        peer: Transaction | None,
        fields: Record | Callable[[], Record],
    ) -> None:
        transactions = [outgoing] if peer is None else [outgoing, peer]
        rows = [self.local[tx.external_id] for tx in transactions if tx.external_id in self.local]
        if any(
            tx.external_id in self.local
            and self.local[tx.external_id]["provider_account_id"] != tx.account_id
            for tx in transactions
        ):
            self._review(transactions, "source_account_changed")
            return
        reserved = {
            row["canonical_id"]
            for row in rows
            if row["canonical_id"] in self.intents or row["firefly_group_id"]
        }
        if len(reserved) > 1:
            self._review(transactions, "conflicting_existing_transaction_mappings")
            return
        canonical = next(iter(reserved), outgoing.external_id)
        ids = {tx.external_id for tx in transactions}
        historical_peers = {
            tx_id
            for tx_id, row in self.local.items()
            if row["canonical_id"] == canonical
            and (row["firefly_group_id"] or canonical in self.intents)
        }
        if canonical not in ids or historical_peers - ids:
            self._review(transactions, "transfer_pair_changed_or_unavailable")
            return

        if (
            not self.verify_existing
            and canonical not in self.intents
            and len(rows) == len(ids)
            and all(row["status"] == "synced" and row["firefly_journal_id"] for row in rows)
            and all(
                self.local[tx.external_id]["source_fingerprint"] == tx.fingerprint
                for tx in transactions
            )
        ):
            self.summary["unchanged"] += 1
            return

        keys = {tx.key for tx in transactions}
        matches = self._lookup(keys, rows)
        if len(matches) > 1:
            self._review(transactions, "multiple_firefly_journals")
            return
        if matches:
            journal = next(iter(matches.values()))
            existing_canonical = journal.fields["external_id"].removeprefix("pluggy:")
            if reserved and existing_canonical != canonical:
                self._review(transactions, "conflicting_external_identifier")
                return
            self._existing(
                transactions,
                existing_canonical,
                journal,
                fields if isinstance(fields, dict) else {},
            )
            return
        if any(row["firefly_group_id"] for row in rows):
            self._review(transactions, "mapped_firefly_journal_missing_or_external_id_changed")
            return
        if canonical in self.intents:
            self._review(transactions, "unconfirmed_firefly_create")
            raise RemoteError("Firefly III", "confirm pending create", ambiguous=True)
        if callable(fields):
            fields = fields()
        if not fields:
            self._review(transactions, "missing_or_ambiguous_counterparty_account")
            return
        if self.dry_run:
            self.summary["would_import"] += 1
            return
        self._create(transactions, canonical, fields)

    def _create(self, transactions: list[Transaction], canonical: str, fields: Record) -> None:
        key = f"pluggy:{canonical}"
        self.state.begin_create(canonical, transactions)
        self.intents.add(canonical)
        try:
            journal = self.firefly.create_transaction({**fields, "external_id": key})
        except RemoteError as exc:
            if not exc.ambiguous:
                self.state.release_create(canonical)
                self.intents.discard(canonical)
                raise
            matches = self.firefly.find_external(key)
            if len(matches) != 1 or matches[0].split_count != 1:
                self._review(transactions, "unconfirmed_firefly_create")
                raise RemoteError("Firefly III", "confirm pending create", ambiguous=True) from None
            journal = matches[0]
            self.summary["recovered"] += 1
        self.state.synchronized(canonical, transactions, journal)
        self.intents.discard(canonical)
        self.summary["imported"] += 1
        if self.on_create:
            self.on_create(journal, fields)

    def _existing(
        self,
        transactions: list[Transaction],
        canonical: str,
        journal: Journal,
        desired: Record,
    ) -> None:
        if journal.split_count != 1:
            self._review(transactions, "firefly_group_has_splits")
            return
        row = self.local.get(canonical)
        known_journal = row and row["firefly_journal_id"] == journal.journal_id
        if len(transactions) == 2 and journal.fields.get("type") != "transfer":
            self._review(transactions, "existing_journal_is_not_a_transfer")
            return
        if (
            len(transactions) == 2
            and not known_journal
            and any(
                journal.fields.get(key) != desired[key] for key in ("source_id", "destination_id")
            )
        ):
            self._review(transactions, "existing_transfer_accounts_do_not_match")
            return
        previous = self.local.get(transactions[0].external_id)
        source = transactions[0].source_values
        old_values = (
            json.loads(previous["source_values"]) if previous and previous["source_values"] else {}
        )
        if old_values and any(
            old_values.get(key) != source[key] for key in ("direction", "currency")
        ):
            self._review(transactions, "source_direction_or_currency_changed")
            return
        if (
            canonical in self.intents
            and old_values
            and any(old_values.get(key) != source[key] for key in ("date", "amount"))
        ):
            self._review(transactions, "source_changed_during_unconfirmed_create")
            return
        patch = {
            field: source[field]
            for field in ("amount", "date")
            if old_values
            and old_values.get(field) != source[field]
            and not same_value(field, source[field], journal.fields.get(field))
        }
        if patch and journal.fields.get("currency_code") != source["currency"]:
            self._review(transactions, "firefly_journal_currency_changed")
            return
        if self.dry_run:
            self.summary["would_update" if patch else "existing"] += 1
            return
        if patch:
            response = self.firefly.update_transaction(journal, patch)
            if any(
                not same_value(key, value, response.fields.get(key)) for key, value in patch.items()
            ):
                raise RemoteError("Firefly III", "confirm updated fields", ambiguous=True)
            journal = response
            self.summary["updated"] += 1
        elif not known_journal or canonical in self.intents:
            self.summary["recovered"] += 1
        else:
            self.summary["existing"] += 1
        unchanged = all(
            (local := self.local.get(tx.external_id)) is not None
            and local["status"] == "synced"
            and not local["review_reason"]
            and local["source_fingerprint"] == tx.fingerprint
            and local["firefly_journal_id"] == journal.journal_id
            for tx in transactions
        )
        if not unchanged:
            self.state.synchronized(canonical, transactions, journal, updated=bool(patch))
