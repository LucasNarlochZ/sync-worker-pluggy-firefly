import hashlib
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

Direction = Literal["out", "in"]
Movement = Literal["ordinary", "transfer", "card_bill", "bill_candidate", "unknown"]
Record = dict[str, Any]

TRANSFERS = {"PIX", "TED", "DOC", "TRANSFERENCIA_MESMA_INSTITUICAO"}
REFUNDS = {"ESTORNO", "CASHBACK"}
SALARY_PORTABILITY = "PORTABILIDADE_SALARIO"


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        raise ValueError("Invalid resource identifier")
    return value


def mapping(value: object) -> Record:
    if isinstance(value, dict):
        return value
    return {}


def timestamp(value: str, zone: ZoneInfo) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)


def tax_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    digits = re.sub(r"[./-]", "", value)
    return digits if re.fullmatch(r"(?:\d{11}|\d{14})", digits) else None


def coordinates(parts: Sequence[object]) -> tuple[str, ...] | None:
    if len(parts) != 3:
        return None
    output = []
    for part in parts:
        if not isinstance(part, str) or not re.fullmatch(r"[0-9-]+", part):
            return None
        output.append(part.replace("-", "").lstrip("0") or "0")
    return tuple(output)


def account_coordinates(account: Record) -> tuple[str, ...] | None:
    transfer_number = mapping(account.get("bankData")).get("transferNumber")
    return coordinates(transfer_number.split("/")) if isinstance(transfer_number, str) else None


@dataclass(frozen=True, slots=True)
class Transaction:
    provider: str
    external_id: str
    account_id: str
    date: datetime
    description: str
    amount: Decimal
    currency: str
    direction: Direction
    status: str
    movement: Movement
    metadata: Record
    fingerprint: str

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.external_id}"

    @property
    def source_values(self) -> dict[str, str]:
        return {
            "amount": format(self.amount, "f"),
            "date": self.date.isoformat(),
            "currency": self.currency,
            "direction": self.direction,
        }


def statement_text(description: str) -> str:
    normalized = unicodedata.normalize("NFKD", description.casefold())
    return "".join(c for c in normalized if not unicodedata.combining(c))


def is_salary_portability(tx: Transaction) -> bool:
    return tx.direction == "in" and (
        tx.metadata["operation"] == SALARY_PORTABILITY
        or (
            tx.movement == "transfer"
            and re.fullmatch(
                r"salario\s+recebido\s*-\s*portabilidade\s*-?",
                statement_text(tx.description).strip(),
            )
            is not None
        )
    )


def is_pix_credit(tx: Transaction) -> bool:
    return tx.direction == "in" and tx.metadata.get("operation") == "PIX"


def classify(
    account: Record, direction: Direction, operation: object, payment: Record, description: str
) -> Movement:
    if account.get("subtype") == "CREDIT_CARD":
        if direction == "out":
            return "unknown" if operation in ("PAGAMENTO", "PAGAMENTO_FATURA") else "ordinary"
        if operation == "PAGAMENTO_FATURA":
            return "card_bill"
        return "ordinary" if operation in REFUNDS else "unknown"
    if direction == "out" and "fatura" in statement_text(description):
        return "bill_candidate"
    if operation in ("RESGATE_APLIC_FINANCEIRA", "RENDIMENTO_APLIC_FINANCEIRA", "OPERACAO_CREDITO"):
        return "unknown"
    if (
        operation == SALARY_PORTABILITY
        or operation in TRANSFERS
        or (payment.get("paymentMethod") in TRANSFERS)
    ):
        return "transfer"
    if direction == "out" and operation in ("BOLETO", "CONVENIO_ARRECADACAO"):
        return "bill_candidate"
    return "ordinary"


def normalize(raw: Record, account: Record, zone: ZoneInfo) -> Transaction:
    account_id = identifier(raw.get("accountId"))
    if account_id != account.get("id"):
        raise ValueError("Transaction account mismatch")
    try:
        raw_amount = raw["amount"]
        if not isinstance(raw_amount, (str, int, Decimal)) or isinstance(raw_amount, bool):
            raise ValueError("Invalid amount")
        signed = Decimal(raw_amount)
        if not signed.is_finite() or abs(signed.adjusted()) > 30 or not signed:
            raise ValueError("Unsupported amount")
        amount = signed.copy_abs()
    except (KeyError, InvalidOperation) as exc:
        raise ValueError("Invalid amount") from exc

    card = account.get("subtype") == "CREDIT_CARD"
    kind = account.get("type")
    source_type = raw.get("type")
    direction: Direction = "out" if (signed > 0 if card else signed < 0) else "in"
    expected_type = "DEBIT" if direction == "out" else "CREDIT"
    if card and kind != "CREDIT":
        raise ValueError("Inconsistent account type")
    if kind == "BANK" and source_type != expected_type:
        raise ValueError("Inconsistent transaction direction")
    if not card and kind == "CREDIT":
        if source_type not in ("DEBIT", "CREDIT"):
            raise ValueError("Missing liability transaction direction")
        direction = "out" if source_type == "DEBIT" else "in"

    currency = raw.get("currencyCode")
    if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
        raise ValueError("Invalid currency")
    status = raw.get("status")
    if status not in ("POSTED", "PENDING"):
        raise ValueError("Invalid source transaction status")
    description = raw.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("Missing description")
    date_text = raw.get("date")
    if not isinstance(date_text, str):
        raise ValueError("Missing transaction date")
    date = timestamp(date_text, zone).astimezone(zone)
    operation = raw.get("operationType")
    if operation is not None and not isinstance(operation, str):
        raise ValueError("Invalid operation type")
    payment = mapping(raw.get("paymentData"))
    party = mapping(payment.get("receiver" if direction == "out" else "payer"))
    document = tax_id(mapping(party.get("documentNumber")).get("value"))
    merchant = mapping(raw.get("merchant"))
    metadata = {
        "merchant_name": merchant.get("name") or merchant.get("businessName"),
        "party_name": party.get("name"),
        "operation": operation,
        "reference": payment.get("referenceNumber"),
        "receiver_reference": payment.get("receiverReferenceId"),
        "counterparty": coordinates(
            [party.get("routingNumber"), party.get("branchNumber"), party.get("accountNumber")]
        ),
        "counterparty_tax": document,
        "provider_id": raw.get("providerId"),
    }
    movement = classify(account, direction, operation, payment, description)
    return Transaction(
        "pluggy",
        identifier(raw.get("id")),
        account_id,
        date,
        description,
        amount,
        currency,
        direction,
        status,
        movement,
        metadata,
        digest(
            [
                account_id,
                date.isoformat(),
                description,
                format(amount, "f"),
                currency,
                direction,
                status,
                movement,
                metadata,
            ]
        ),
    )
