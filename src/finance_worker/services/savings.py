import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from time import time

from finance_worker.clients.firefly import Firefly
from finance_worker.domain.errors import RemoteError
from finance_worker.domain.transactions import Record, Transaction, identifier, mapping
from finance_worker.repositories.state import State
from finance_worker.services.account_mapping import ASSETS, target_type

KINDS = {"contribution", "withdrawal", "redemption", "income", "review"}
SELECTORS = {"description", "operation", "merchant", "reference"}


def amount(value: object) -> Decimal | None:
    if not isinstance(value, (Decimal, str, int)) or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(value)
        return parsed if parsed.is_finite() else None
    except InvalidOperation:
        return None


def checked_rules(value: object, account: str | None) -> list[Record]:
    if not isinstance(value, list) or not value and not account:
        raise ValueError("Provide a JSON array of savings rules")
    for rule in value:
        if not isinstance(rule, dict) or rule.get("kind") not in KINDS:
            raise ValueError("Invalid savings rule kind")
        if rule.get("direction") not in ("in", "out") or rule.get("account") not in (
            "source",
            "savings",
        ):
            raise ValueError("Each rule needs an account and direction")
        if rule["account"] == "savings" and not account:
            raise ValueError("Savings-side rules require a separate provider account")
        expected = "out" if rule["kind"] == "contribution" else "in"
        if rule["account"] == "savings" and rule["kind"] != "income":
            expected = "in" if expected == "out" else "out"
        if rule["kind"] != "review" and rule["direction"] != expected:
            raise ValueError("Rule direction conflicts with its movement")
        keys = rule.keys() - {"kind", "account", "direction"}
        if (
            not keys
            or keys - SELECTORS
            or any(not isinstance(rule[key], str) or not rule[key].strip() for key in keys)
        ):
            raise ValueError("Each rule needs at least one supported evidence selector")
        if "description" in keys:
            try:
                pattern = re.compile(rule["description"], re.IGNORECASE)
            except re.error as exc:
                raise ValueError("Invalid savings description pattern") from exc
            if pattern.search(""):
                raise ValueError("Description pattern must not match empty text")
    return value


def rule_matches(rule: Record, tx: Transaction) -> bool:
    if rule["direction"] != tx.direction:
        return False
    for key in rule.keys() & SELECTORS:
        if key == "description":
            if not re.search(rule[key], " ".join(tx.description.split()), re.IGNORECASE):
                return False
        elif key == "merchant":
            value = tx.metadata.get("merchant_name")
            if not isinstance(value, str) or " ".join(value.split()).casefold() != (
                " ".join(rule[key].split()).casefold()
            ):
                return False
        elif tx.metadata.get(key) != rule[key]:
            return False
    return True


@dataclass(frozen=True)
class SavingsMatch:
    product: Record
    kind: str


class Savings:
    def __init__(self, state: State, firefly: Firefly):
        self.state = state
        self.firefly = firefly
        self.ready = state.finance_ready()

    def mappings(self) -> list[Record]:
        if not self.ready:
            return []
        rows = self.state.rows("SELECT * FROM savings_mapping ORDER BY id")
        for row in rows:
            row["detection_rules"] = json.loads(row["detection_rules"])
        return rows

    def movements(self) -> list[Record]:
        return (
            self.state.rows("SELECT * FROM savings_movement ORDER BY canonical_id")
            if (self.ready)
            else []
        )

    def add(
        self,
        source: Record,
        target: str,
        piggy: str | None,
        account: str | None,
        investment: str | None,
        rules: object,
        *,
        dry: bool = False,
    ) -> int | None:
        if not self.ready:
            raise ValueError("Finish the legacy migration before configuring savings")
        source_id = source["pluggy_account_id"]
        if account == source_id or target == source["firefly_account_id"]:
            raise ValueError("Checking and savings accounts must be distinct")
        parsed = checked_rules(rules, account)
        product = {
            "source_firefly_account_id": source["firefly_account_id"],
            "savings_firefly_account_id": target,
            "firefly_piggy_bank_id": piggy,
        }
        self.targets(product)
        for row in self.mappings():
            if (
                target == row["savings_firefly_account_id"]
                or account
                and account == row["provider_account_id"]
                or investment
                and investment == row["provider_investment_id"]
                or piggy
                and piggy == row["firefly_piggy_bank_id"]
            ):
                raise ValueError("Account, investment, or goal already has a savings mapping")
        if dry:
            return None
        with self.state.db.write() as conn:
            return int(
                conn.exec_driver_sql(
                    """
                INSERT INTO savings_mapping (provider_item_id, source_provider_account_id,
                    provider_account_id, provider_investment_id, source_firefly_account_id,
                    savings_firefly_account_id, firefly_piggy_bank_id, detection_rules,
                    created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
                """,
                    (
                        source["item_id"],
                        source_id,
                        account,
                        investment,
                        source["firefly_account_id"],
                        target,
                        piggy,
                        json.dumps(parsed),
                        time(),
                        time(),
                    ),
                ).scalar_one()
            )

    def targets(self, product: Record) -> tuple[Record, Record]:
        source_id = product["source_firefly_account_id"]
        savings_id = product["savings_firefly_account_id"]
        source, target = self.firefly.account(source_id), self.firefly.account(savings_id)
        for entity, key in ((source, source_id), (target, savings_id)):
            if (
                not entity
                or entity.get("id") != key
                or target_type(entity) not in ASSETS
                or mapping(entity.get("attributes")).get("active") is not True
                or mapping(entity.get("attributes")).get("account_role") == "ccAsset"
            ):
                raise ValueError("Savings mappings require two active Firefly III asset accounts")
        attrs = mapping((target or {}).get("attributes"))
        currency = attrs.get("currency_code")
        if not currency or currency != mapping((source or {}).get("attributes")).get(
            "currency_code"
        ):
            raise ValueError("Checking and savings currencies must match")
        piggy_id = product["firefly_piggy_bank_id"]
        if not piggy_id:
            return attrs, {}
        if (
            not isinstance(piggy_id, str)
            or not piggy_id.isascii()
            or not piggy_id.isdecimal()
            or (not 0 < int(piggy_id) <= 2147483647)
        ):
            raise ValueError("Invalid Piggy Bank ID")
        piggy = self.firefly.piggy_bank(piggy_id)
        goal = mapping((piggy or {}).get("attributes"))
        linked = goal.get("accounts")
        if (
            (piggy or {}).get("id") != piggy_id
            or goal.get("active") is not True
            or goal.get("currency_code") != currency
            or not isinstance(linked, list)
            or {mapping(entry).get("account_id") for entry in linked} != {savings_id}
            or len(linked) != 1
        ):
            raise ValueError("Piggy Bank must be active and linked solely to the savings asset")
        return attrs, goal

    def initialize(
        self,
        mapping_id: int,
        start: str,
        balance: str | None,
        allocation: str | None,
        *,
        dry: bool,
    ) -> Record:
        cutover = date.fromisoformat(start).isoformat()
        product = next((row for row in self.mappings() if row["id"] == mapping_id), None)
        if not product or not product["active"] or product["strategy"]:
            raise ValueError("Select an active, uninitialized mapping")
        target, piggy = self.targets(product)
        strategy = "historical" if balance is None and allocation is None else "opening"
        expected = amount(balance if strategy == "opening" else "0")
        allocated = amount(allocation if allocation is not None else "0")
        if (
            expected is None
            or allocated is None
            or expected < 0
            or allocated < 0
            or allocated > expected
            or (allocation is not None and not piggy)
            or (strategy == "opening" and piggy and allocation is None)
        ):
            raise ValueError(
                "Supply valid opening amounts and explicitly confirm the goal allocation"
            )
        if amount(target.get("current_balance")) != expected or (
            piggy and amount(mapping(piggy["accounts"][0]).get("current_amount")) != allocated
        ):
            raise ValueError(
                "Set or confirm the opening balance and allocation in Firefly III first"
            )
        if (
            strategy == "historical"
            and next(self.firefly.account_transactions(product["savings_firefly_account_id"]), None)
            is not None
        ):
            raise ValueError(
                "Historical reconstruction requires an empty Firefly III savings ledger"
            )
        preview = {
            "id": mapping_id,
            "strategy": strategy,
            "first_import_date": cutover,
            "opening_balance": str(expected),
            "opening_allocation": str(allocated),
        }
        if not dry:
            self.state.write(
                "UPDATE savings_mapping SET strategy=?, start_date=?, opening_balance=?, "
                "opening_allocation=?, updated_at=? WHERE id=? AND active=1 AND strategy IS NULL",
                (strategy, cutover, str(expected), str(allocated), time(), mapping_id),
            )
        return preview

    @staticmethod
    def classify(
        products: list[Record],
        tx: Transaction,
        peer: Transaction | None,
    ) -> list[SavingsMatch]:
        matches = {}
        for product in products:
            source = product["source_provider_account_id"]
            savings = product["provider_account_id"]
            if peer and savings and {tx.account_id, peer.account_id} == {source, savings}:
                checking = tx if tx.account_id == source else peer
                kind = "contribution" if checking.direction == "out" else "withdrawal"
                matches[product["id"], kind] = SavingsMatch(product, kind)
            for part in (tx, peer):
                if part is None or part.account_id not in (source, savings):
                    continue
                side = "source" if part.account_id == source else "savings"
                for rule in product["detection_rules"]:
                    if rule["account"] == side and rule_matches(rule, part):
                        kind = "withdrawal" if rule["kind"] == "redemption" else rule["kind"]
                        matches[product["id"], kind] = SavingsMatch(product, kind)
        return list(matches.values())

    def reserve(self, canonical: str, product: Record, fields: Record, signed: Decimal) -> bool:
        args = (
            product["id"],
            fields["source_id"],
            fields["destination_id"],
            fields["currency_code"],
            format(signed, "f"),
            product["firefly_piggy_bank_id"],
        )
        self.state.write(
            """
            INSERT INTO savings_movement
                (canonical_id, mapping_id, source_id, destination_id, currency,
                 expected_amount, piggy_bank_id) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(canonical_id) DO NOTHING
            """,
            (canonical, *args),
        )
        stored = self.state.rows(
            "SELECT mapping_id, source_id, destination_id, currency, expected_amount, "
            "piggy_bank_id "
            "FROM savings_movement WHERE canonical_id=?",
            (canonical,),
        )[0]
        return amount(stored.pop("expected_amount")) == signed and stored == {
            "mapping_id": product["id"],
            "source_id": fields["source_id"],
            "destination_id": fields["destination_id"],
            "currency": fields["currency_code"],
            "piggy_bank_id": product["firefly_piggy_bank_id"],
        }

    def audit(self, summary: Counter[str], *, dry: bool, full: bool) -> None:
        transactions = self.state.transactions()
        events: dict[str, list[Record]] = {}
        for row in self.movements():
            if not full and row["status"] == "confirmed":
                continue
            local = transactions.get(row["canonical_id"], {})
            group = local.get("firefly_group_id")
            journal_id = local.get("firefly_journal_id")
            piggy = row["piggy_bank_id"]
            event_id = None
            status = "pending"
            try:
                if not group:
                    status = "missing_savings_transfer" if full else "pending"
                else:
                    journal = next(
                        (
                            entry
                            for entry in self.firefly.transaction(group)
                            if entry.journal_id == journal_id and entry.split_count == 1
                        ),
                        None,
                    )
                    if journal is None or not self.matches_transfer(row, journal.fields):
                        status = "missing_savings_transfer"
                    elif piggy:
                        if piggy not in events:
                            events[piggy] = list(self.firefly.piggy_events(piggy))
                        linked = [
                            entry
                            for entry in events[piggy]
                            if str(mapping(entry.get("attributes")).get("transaction_journal_id"))
                            == journal_id
                        ]
                        if len(linked) > 1:
                            status = "duplicate_piggy_contributions"
                        elif not linked:
                            status = "missing_piggy_allocation"
                        else:
                            event_id = identifier(linked[0].get("id"))
                            attrs = mapping(linked[0].get("attributes"))
                            status = (
                                "confirmed"
                                if (
                                    amount(attrs.get("amount")) == amount(row["expected_amount"])
                                    and attrs.get("currency_code", row["currency"])
                                    == row["currency"]
                                )
                                else "piggy_amount_mismatch"
                            )
                    else:
                        status = "confirmed"
            except (RemoteError, ValueError):
                status = "failed_piggy_verification" if piggy else "failed_savings_verification"
            if status != "pending":
                summary[status if status != "confirmed" else "confirmed_savings_transfers"] += 1
            if not dry:
                self.state.write(
                    "UPDATE savings_movement SET firefly_group_id=?, firefly_journal_id=?, "
                    "event_id=?, status=? WHERE canonical_id=?",
                    (group, journal_id, event_id, status, row["canonical_id"]),
                )

    @staticmethod
    def matches_transfer(row: Record, fields: Record) -> bool:
        expected = amount(row["expected_amount"])
        return (
            expected is not None
            and fields.get("type") == "transfer"
            and fields.get("external_id") == f"pluggy:{row['canonical_id']}"
            and fields.get("source_id") == row["source_id"]
            and fields.get("destination_id") == row["destination_id"]
            and fields.get("currency_code") == row["currency"]
            and amount(fields.get("amount")) == abs(expected)
        )
