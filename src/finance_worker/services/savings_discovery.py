from finance_worker.clients.pluggy import Pluggy
from finance_worker.domain.transactions import Record


def discover_products(pluggy: Pluggy, item_id: str) -> Record:
    accounts = pluggy.accounts(item_id)
    investments = pluggy.investments(item_id)
    return {
        "item_id": item_id,
        "accounts": [
            {key: row.get(key) for key in ("id", "name", "type", "subtype", "currencyCode")}
            for row in accounts
        ],
        "investments": None
        if investments is None
        else [
            {
                key: row.get(key)
                for key in ("id", "name", "type", "subtype", "issuer", "currencyCode")
            }
            for row in investments
        ],
        "investment_status": (
            "unavailable" if investments is None else "available" if investments else "empty"
        ),
    }
