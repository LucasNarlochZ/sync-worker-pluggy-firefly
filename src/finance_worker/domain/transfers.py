from collections import defaultdict

from finance_worker.domain.transactions import (
    Record,
    Transaction,
    account_coordinates,
    is_pix_credit,
    is_salary_portability,
    tax_id,
)


def same_reference(left: Transaction, right: Transaction) -> bool:
    for key in ("reference", "receiver_reference"):
        value = left.metadata[key]
        if isinstance(value, str) and len(value) >= 6 and value == right.metadata[key]:
            return True
    return False


def proven_external(transaction: Transaction, accounts: dict[str, Record]) -> bool:
    own = {tax_id(account.get("taxNumber")) for account in accounts.values()}
    other = transaction.metadata["counterparty_tax"]
    if not other or other in own:
        return False
    if not is_pix_credit(transaction) or accounts[transaction.account_id].get("type") != "BANK":
        return None not in own
    payer_account = transaction.metadata["counterparty"]
    if payer_account is not None and any(
        payer_account == account_coordinates(account) for account in accounts.values()
    ):
        return False
    return all(
        tax_id(account.get("taxNumber")) is not None
        for account in accounts.values()
        if account.get("subtype") != "CREDIT_CARD"
    )


def unmatched_salary_credit(
    transaction: Transaction, accounts: dict[str, Record], candidates: list[Transaction]
) -> bool:
    if accounts[transaction.account_id].get("type") != "BANK" or not is_salary_portability(
        transaction
    ):
        return False
    sender = transaction.metadata["counterparty"]
    document = transaction.metadata["counterparty_tax"]
    if any(
        (sender is not None and sender == account_coordinates(account))
        or (document is not None and document == tax_id(account.get("taxNumber")))
        for account in accounts.values()
    ):
        return False
    return not any(
        other.direction == "out"
        and other.account_id != transaction.account_id
        and accounts[other.account_id].get("type") == "BANK"
        and other.status == "POSTED"
        and other.currency == transaction.currency
        and other.amount == transaction.amount
        and abs((other.date.date() - transaction.date.date()).days) <= 3
        for other in candidates
    )


def compatible(out: Transaction, incoming: Transaction, accounts: dict[str, Record]) -> bool:
    out_account = accounts[out.account_id]
    in_account = accounts[incoming.account_id]
    if incoming.movement == "card_bill":
        if out_account.get("type") != "BANK" or out.movement not in ("bill_candidate", "transfer"):
            return False
        return same_reference(out, incoming) or (
            out.movement == "bill_candidate"
            and "fatura" in out.description.casefold()
            and out_account.get("itemId") == in_account.get("itemId")
        )
    if "CREDIT_CARD" in (out_account.get("subtype"), in_account.get("subtype")):
        return False
    if "transfer" not in (out.movement, incoming.movement):
        return False
    if proven_external(out, accounts) or proven_external(incoming, accounts):
        return False
    to = account_coordinates(in_account)
    origin = account_coordinates(out_account)
    return (
        same_reference(out, incoming)
        or (to is not None and out.metadata["counterparty"] == to)
        or (origin is not None and incoming.metadata["counterparty"] == origin)
    )


def match_transfers(
    transactions: list[Transaction],
    accounts: dict[str, Record],
    mappings: dict[str, str],
) -> dict[str, str]:
    deposits = defaultdict(list)
    candidates: dict[str, set[str]] = defaultdict(set)
    for tx in transactions:
        if tx.direction == "in" and tx.account_id in mappings and tx.status == "POSTED":
            deposits[(tx.currency, tx.amount)].append(tx)
    for tx in transactions:
        if tx.direction != "out" or tx.account_id not in mappings or tx.status != "POSTED":
            continue
        for peer in deposits[(tx.currency, tx.amount)]:
            if mappings[tx.account_id] == mappings[peer.account_id]:
                continue
            if abs((tx.date.date() - peer.date.date()).days) > 3:
                continue
            if compatible(tx, peer, accounts):
                candidates[tx.external_id].add(peer.external_id)
                candidates[peer.external_id].add(tx.external_id)
    return {
        key: peer
        for key, peers in candidates.items()
        if len(peers) == 1
        for peer in peers
        if candidates[peer] == {key}
    }
