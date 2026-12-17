import re
from collections import Counter

from finance_worker.clients.firefly import Firefly, Journal
from finance_worker.domain.transactions import Record, Transaction, is_pix_credit, mapping
from finance_worker.repositories.state import State
from finance_worker.services.account_mapping import target_type

REFERENCE = re.compile(
    r"(?:^|\s+)(?:REF(?:ER[EÊ]NCIA)?|NSU|ENDTOEND)\s*[:#]\s*[A-Z0-9-]{6,}$",
    re.IGNORECASE,
)
PIX_SENDER = re.compile(r"^pix recebido(?:\s*-\s*|$)", re.IGNORECASE)


def clean_name(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


class Counterparties:
    def __init__(self, state: State, firefly: Firefly):
        self.state = state
        self.firefly = firefly
        self.aliases = state.counterparty_aliases()
        self.catalog: dict[str, list[Record]] = {}

    def accounts(self, kind: str) -> list[Record]:
        if kind not in self.catalog:
            self.catalog[kind] = [
                row
                for row in self.firefly.accounts(kind)
                if target_type(row) in (kind, f"{kind} account")
            ]
        return self.catalog[kind]

    def resolve(self, tx: Transaction, *, credit: bool, fallback_id: str = "") -> Record:
        kind, side = ("revenue", "source") if credit else ("expense", "destination")
        merchant = clean_name(tx.metadata.get("merchant_name"))
        party = clean_name(tx.metadata.get("party_name"))
        description = clean_name(tx.description)
        normalized = REFERENCE.sub("", description).strip()
        if credit and is_pix_credit(tx):
            sender_prefix = PIX_SENDER.match(normalized)
            sender = normalized[sender_prefix.end() :].strip() if sender_prefix else ""
            if sender_prefix:
                normalized = sender
            candidates = (party, sender, merchant, normalized)
            alias_candidates = (party, sender, merchant, description, normalized)
        else:
            candidates = (merchant, party, normalized)
            alias_candidates = (merchant, party, description, normalized)
        alias = next(
            (
                self.aliases[key]
                for value in alias_candidates
                if (key := value.casefold()) in self.aliases
            ),
            None,
        )
        name = alias or next((value for value in candidates if value), f"Unknown {kind.title()}")
        if len(name) > 255:
            name = f"Unknown {kind.title()}"
        if fallback_id and alias is None:
            target = self.firefly.account(fallback_id)
            if (
                target
                and target_type(target) in (kind, f"{kind} account")
                and (mapping(target.get("attributes")).get("active") is True)
            ):
                return {f"{side}_id": fallback_id}
        matches = [
            row
            for row in self.accounts(kind)
            if clean_name(mapping(row.get("attributes")).get("name")).casefold() == name.casefold()
        ]
        if len(matches) == 1 and mapping(matches[0].get("attributes")).get("active") is True:
            return {f"{side}_id": matches[0]["id"]}
        if matches:
            return {}
        return {f"{side}_name": name}

    def remember(self, journal: Journal, fields: Record) -> None:
        kind, side = {
            "deposit": ("revenue", "source"),
            "withdrawal": ("expense", "destination"),
        }.get(str(fields.get("type")), ("", ""))
        if not kind:
            return
        tx = journal.fields
        name = clean_name(tx.get(f"{side}_name"))
        account_id = tx.get(f"{side}_id")
        if f"{side}_name" in fields:
            self.catalog.pop(kind, None)
        if name and isinstance(account_id, str) and self.state.finance_ready():
            self.state.write(
                "INSERT INTO counterparty_mapping VALUES (?, ?, ?, ?) "
                "ON CONFLICT(kind, name_key) DO UPDATE SET name=excluded.name, "
                "firefly_account_id=excluded.firefly_account_id",
                (kind, name.casefold(), name, account_id),
            )

    def audit(self, summary: Counter[str]) -> None:
        if not self.state.finance_ready():
            return
        tracked = self.state.rows("SELECT * FROM counterparty_mapping")
        for kind in {row["kind"] for row in tracked}:
            accounts = self.accounts(kind)
            names = Counter(
                clean_name(mapping(row.get("attributes")).get("name")).casefold()
                for row in accounts
            )
            active = {
                row["id"]
                for row in accounts
                if mapping(row.get("attributes")).get("active") is True
            }
            for row in tracked:
                if row["kind"] != kind:
                    continue
                if row["firefly_account_id"] not in active:
                    summary["missing_counterparty_accounts"] += 1
                if names[row["name_key"]] > 1:
                    summary["duplicate_counterparty_mappings"] += 1
