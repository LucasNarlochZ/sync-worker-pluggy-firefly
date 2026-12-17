import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from finance_worker.clients.firefly import Firefly
from finance_worker.clients.pluggy import Pluggy
from finance_worker.config import Settings
from finance_worker.database import Database
from finance_worker.domain.transactions import Record
from finance_worker.repositories.state import State
from finance_worker.services.synchronization import Synchronizer


@dataclass
class FinanceAPI:
    source: Record = field(
        default_factory=lambda: json.loads(
            Path(__file__).with_name("fixtures").joinpath("pluggy.json").read_text()
        )
    )
    journals: dict[str, Record] = field(default_factory=dict)
    firefly_writes: list[Record] = field(default_factory=list)
    timeout: str = ""
    piggies: Record = field(default_factory=dict)
    fail_events: bool = False
    event_count: int = 1
    firefly_accounts: Record = field(
        default_factory=lambda: {
            "1": {"type": "asset", "currency_code": "BRL", "active": True},
            "2": {"type": "expense", "currency_code": "BRL", "active": True},
            "3": {"type": "revenue", "currency_code": "BRL", "active": True},
            "4": {
                "type": "asset",
                "account_role": "ccAsset",
                "currency_code": "BRL",
                "active": True,
            },
        }
    )

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "api.pluggy.ai":
            return self.pluggy(path, request)
        if path == "/api/v1/about/user":
            return httpx.Response(200, json={"data": {"id": "user"}})
        if path == "/api/v1/accounts":
            assert request.method == "GET"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": key, "attributes": attrs}
                        for key, attrs in self.firefly_accounts.items()
                    ],
                    "links": {"next": None},
                },
            )
        if path.startswith("/api/v1/piggy-banks/"):
            parts = path.split("/")
            key = parts[4]
            if parts[-1] == "events":
                if self.fail_events:
                    return httpx.Response(503)
                events = []
                for group in self.journals.values():
                    tx = group["attributes"]["transactions"][0]
                    if str(tx.get("piggy_bank_id")) == key:
                        sign = "-" if tx["source_id"] == "5" else ""
                        events.append(
                            {
                                "id": group["id"],
                                "attributes": {
                                    "amount": sign + tx["amount"],
                                    "currency_code": tx["currency_code"],
                                    "transaction_journal_id": tx["transaction_journal_id"],
                                },
                            }
                        )
                observed = [
                    {**event, "id": f"{event['id']}-{index}"}
                    for event in events
                    for index in range(self.event_count)
                ]
                return httpx.Response(200, json={"data": observed, "links": {"next": None}})
            if key not in self.piggies:
                return httpx.Response(404)
            return httpx.Response(200, json={"data": {"id": key, "attributes": self.piggies[key]}})
        if path.endswith("/transactions") and "/accounts/" in path:
            return httpx.Response(200, json={"data": [], "links": {"next": None}})
        if path.startswith("/api/v1/accounts/"):
            account_id = path.rsplit("/", 1)[1]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": account_id,
                        "attributes": self.firefly_accounts[account_id],
                    }
                },
            )
        if path == "/api/v1/search/transactions":
            key = request.url.params["query"].split('"')[1]
            groups = [
                row
                for row in self.journals.values()
                if row["attributes"]["transactions"][0]["external_id"] == key
            ]
            return httpx.Response(200, json={"data": groups, "links": {"next": None}})
        if path == "/api/v1/transactions":
            assert request.method == "POST"
            data = json.loads(request.content)
            self.firefly_writes.append(data)
            group_id = str(len(self.journals) + 1)
            if self.timeout == "before":
                raise httpx.ReadTimeout("write uncertain", request=request)
            journal = {"transaction_journal_id": "journal-" + group_id, **data["transactions"][0]}
            for side, kind in (("source", "revenue"), ("destination", "expense")):
                if name := journal.get(f"{side}_name"):
                    key = "new-" + group_id
                    assert journal["type"] == ("deposit" if kind == "revenue" else "withdrawal")
                    self.firefly_accounts[key] = {"type": kind, "name": name, "active": True}
                    journal[f"{side}_id"] = key
                elif attrs := self.firefly_accounts.get(str(journal.get(f"{side}_id"))):
                    journal[f"{side}_name"] = attrs.get("name")

            group = {"id": group_id, "attributes": {"transactions": [journal]}}
            self.journals[group_id] = group
            if self.timeout == "after":
                raise httpx.ReadTimeout("write uncertain", request=request)
            return httpx.Response(201, json={"data": group})
        group_id = path.rsplit("/", 1)[1]
        if group_id not in self.journals:
            return httpx.Response(404)
        group = self.journals[group_id]
        if request.method == "PUT":
            data = json.loads(request.content)
            self.firefly_writes.append(data)
            group["attributes"]["transactions"][0].update(data["transactions"][0])
        return httpx.Response(200, json={"data": group})

    def pluggy(self, path: str, request: httpx.Request) -> httpx.Response:
        if path == "/investments":
            return httpx.Response(403)
        if path == "/auth":
            return httpx.Response(200, json={"apiKey": "demo"})
        if path == "/items/item":
            return httpx.Response(200, json=self.source["item"])
        if path == "/accounts":
            return httpx.Response(
                200,
                json={
                    "results": self.source.get("accounts", [self.source["account"]]),
                    "totalPages": 1,
                },
            )
        assert path == "/v2/transactions"
        rows = self.source.get("transactions", [self.source["transaction"]])
        ids = request.url.params.get("ids")
        return httpx.Response(
            200,
            json={
                "next": None,
                "results": [
                    row
                    for row in rows
                    if row["accountId"] == request.url.params["accountId"]
                    and (ids is None or row["id"] in ids.split(","))
                ],
            },
        )


@pytest.fixture
def integration(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db_url = f"sqlite:///{tmp_path}/finance.db"
    db = Database(db_url)
    db.migrate()
    state = State(db)
    state.map_account("bank", "item", "1", None)
    settings = Settings(
        database_url=db_url,
        pluggy_item_ids="item",
        pluggy_client_id="client",
        pluggy_client_secret=SecretStr("secret"),
        firefly_base_url="https://firefly.test",
        firefly_access_token=SecretStr("token"),
        firefly_expense_account_id="2",
        firefly_revenue_account_id="3",
    )
    api = FinanceAPI()
    with httpx.Client(transport=httpx.MockTransport(api.handle)) as http:
        yield (
            api,
            state,
            Synchronizer(
                settings,
                state,
                Pluggy(http, "client", "secret"),
                Firefly(http, "https://firefly.test", "token"),
            ),
        )


def test_bootstrap_repeats_independent_identical_purchases_and_dry_run(integration):
    api, state, sync = integration
    api.source["transactions"] = [
        api.source["transaction"],
        {**api.source["transaction"], "id": "two"},
    ]
    summary = sync.run(dry_run=True)
    assert summary["would_import"] == 2
    assert not state.transactions()
    assert not api.firefly_writes
    sync.run()
    sync.run()
    assert len(api.journals) == 2
    assert len(api.firefly_writes) == 2
    state.write("DELETE FROM transaction_mapping WHERE provider_transaction_id='purchase'")
    sync.run()
    assert state.transactions()["purchase"]["firefly_group_id"]
    assert len(api.firefly_writes) == 2


def test_timeout_recovery_and_manual_edits(integration):
    api, state, sync = integration
    api.timeout = "after"
    sync.run()
    assert state.transactions()["purchase"]["firefly_group_id"] == "1"
    assert len(api.firefly_writes) == 1
    journal = api.journals["1"]["attributes"]["transactions"][0]
    changes = {
        "description": "My wording",
        "source_id": "55",
        "category_id": "20",
        "budget_id": "11",
        "tags": ["mine"],
        "notes": "keep",
    }
    journal.update(changes)
    api.source["transaction"]["amount"] = -13.25
    sync.run()
    assert journal["amount"] == "13.25"
    assert all(journal[k] == v for k, v in changes.items())
    assert api.firefly_writes[-1] == {
        "apply_rules": False,
        "transactions": [{"transaction_journal_id": "journal-1", "amount": "13.25"}],
    }


def test_unconfirmed_write_is_held_even_after_restart(integration):
    api, state, sync = integration
    api.timeout = "before"
    sync.run()
    assert state.intents() == {"purchase"}
    api.timeout = ""
    sync.run()
    assert len(api.firefly_writes) == 1
    assert state.reviews(10)[0]["review_reason"] == "unconfirmed_firefly_create"


def test_expired_and_empty_sources_preserve_existing_history(integration):
    api, state, sync = integration
    sync.run()
    api.source["item"]["consentExpiresAt"] = "2000-01-01T00:00:00Z"
    api.source["accounts"] = []
    assert sync.run()["blocked_items"] == 1
    assert state.transactions()["purchase"]["status"] == "synced"
    api.source["item"]["consentExpiresAt"] = "2099-01-01T00:00:00Z"
    assert sync.run()["blocked_items"] == 1
    assert state.transactions()["purchase"]["status"] == "synced"


def test_card_bill_and_bank_debit_become_one_transfer(integration):
    api, state, sync = integration
    state.map_account("card", "item", "4", None)
    account = api.source["account"]
    entry = api.source["transaction"]
    api.source["accounts"] = [
        account,
        {**account, "id": "card", "type": "CREDIT", "subtype": "CREDIT_CARD"},
    ]
    bank = {**entry, "description": "Pagamento fatura", "operationType": "BOLETO"}
    card = {
        **entry,
        "id": "bill",
        "accountId": "card",
        "type": "CREDIT",
        "operationType": "PAGAMENTO_FATURA",
    }
    api.source["transactions"] = [bank, card]
    sync.run()
    assert len(api.firefly_writes) == 1
    fields = api.firefly_writes[0]["transactions"][0]
    assert (fields["type"], fields["source_id"], fields["destination_id"]) == ("transfer", "1", "4")
    assert state.transactions()["bill"]["firefly_journal_id"] == "journal-1"


def test_concurrent_synchronization_and_reconciliation_are_serialized(integration):
    api, state, sync = integration
    with ThreadPoolExecutor(max_workers=2) as pool:
        bootstrap = pool.submit(sync.run, mode="bootstrap")
        reconcile = pool.submit(sync.run, mode="reconcile")
        bootstrap.result()
        reconcile.result()
    assert len(api.firefly_writes) == 1
    api.source["transactions"] = []
    sync.run(mode="reconcile")
    assert state.transactions()["purchase"]["status"] == "synced"
    assert len(api.journals) == 1


def test_replacement_mapping_requires_cutover(integration):
    _, state, _ = integration
    with pytest.raises(ValueError, match="active"):
        state.map_account("replacement", "new-item", "1", None)
    state.unmap_account("bank")
    with pytest.raises(ValueError, match="explicit"):
        state.map_account("replacement", "new-item", "1", None)
    state.map_account("replacement", "new-item", "1", "2026-08-01")
    assert list(state.mappings()) == ["replacement"]


def test_liability_withdrawal_uses_existing_liability_account(integration):
    api, state, sync = integration
    api.firefly_accounts["1"]["type"] = "loan"
    api.source["account"].update({"type": "CREDIT", "subtype": "LOAN"})
    api.source["transaction"]["operationType"] = "TARIFA"
    sync.run()
    assert state.transactions()["purchase"]["status"] == "synced"
    fields = api.firefly_writes[0]["transactions"][0]
    assert (fields["type"], fields["source_id"], fields["destination_id"]) == (
        "withdrawal",
        "1",
        "2",
    )


def test_review_when_amount_exceeds_firefly_currency_precision(integration):
    api, state, sync = integration
    api.firefly_accounts["1"]["currency_decimal_places"] = 2
    api.source["transaction"]["amount"] = -12.345
    sync.run()
    assert state.reviews(10)[0]["review_reason"] == "firefly_currency_precision"
    assert not api.firefly_writes


def test_reconciliation_detects_a_missing_firefly_journal_outside_current_history(integration):
    api, state, sync = integration
    sync.run()
    api.journals.clear()
    api.source["transactions"] = []
    sync.run(mode="reconcile")
    assert (
        state.reviews(10)[0]["review_reason"]
        == "mapped_firefly_journal_missing_or_external_id_changed"
    )
    assert len(api.firefly_writes) == 1


def test_crash_after_remote_create_recovers_from_durable_intent(integration, monkeypatch):
    api, state, sync = integration
    real_commit = state.synchronized

    def interrupted(*args, **kwargs):
        raise RuntimeError("simulated process failure before SQLite commit")

    monkeypatch.setattr(state, "synchronized", interrupted)
    with pytest.raises(RuntimeError, match="simulated"):
        sync.run()
    assert len(api.journals) == 1
    assert state.intents() == {"purchase"}
    monkeypatch.setattr(state, "synchronized", real_commit)
    sync.run()
    assert len(api.firefly_writes) == 1
    assert state.intents() == set()
    assert state.transactions()["purchase"]["firefly_journal_id"] == "journal-1"


def test_incomplete_source_snapshot_defers_a_transfer_pair(integration):
    api, state, sync = integration
    state.map_account("missing", "absent", "5", None)
    state.map_account("card", "item", "4", None)
    account = api.source["account"]
    entry = api.source["transaction"]
    api.source["accounts"] = [
        account,
        {**account, "id": "card", "type": "CREDIT", "subtype": "CREDIT_CARD"},
    ]
    api.source["transactions"] = [
        {**entry, "description": "Pagamento fatura", "operationType": "BOLETO"},
        {
            **entry,
            "id": "bill",
            "accountId": "card",
            "type": "CREDIT",
            "operationType": "PAGAMENTO_FATURA",
        },
    ]
    sync.run()
    assert not api.firefly_writes
    assert {row["review_reason"] for row in state.reviews(10)} == {
        "incomplete_transfer_snapshot",
    }


@pytest.mark.parametrize(
    ("direction", "description", "field", "name"),
    [
        ("out", "  Acme  Store  REF: 123456789  ", "destination_name", "Acme Store"),
        ("in", "Example Payroll", "source_name", "Example Payroll"),
        ("out", "REF: 123456789", "destination_name", "Unknown Expense"),
        ("in", "REF: 123456789", "source_name", "Unknown Revenue"),
    ],
)
def test_native_counterparty_creation(integration, direction, description, field, name):
    api, _, sync = integration
    sync.settings.firefly_expense_account_id = ""
    sync.settings.firefly_revenue_account_id = ""
    api.source["transaction"].update(
        description=description,
        amount=-10 if direction == "out" else 10,
        type="DEBIT" if direction == "out" else "CREDIT",
    )
    sync.run()
    assert api.firefly_writes[0]["transactions"][0][field] == name


def test_counterparty_alias_reuses_existing_account(integration):
    api, state, sync = integration
    state.set_counterparty_alias("Amazon BR", "Amazon")
    api.firefly_accounts["7"] = {"name": "AMAZON", "type": "expense", "active": True}
    api.source["transaction"].update(merchant={"name": " amazon  br "})
    sync.run()
    assert api.firefly_writes[0]["transactions"][0]["destination_id"] == "7"


@pytest.mark.parametrize(
    ("kind", "amount", "direction", "expected"),
    [
        ("contribution", -500, "out", ("transfer", "1", "5", "500")),
        ("withdrawal", 500, "in", ("transfer", "5", "1", "-500")),
        ("redemption", 500, "in", ("transfer", "5", "1", "-500")),
        ("income", 5, "in", ("deposit", "3", "5", None)),
    ],
)
def test_savings_movement_and_restart(integration, kind, amount, direction, expected):
    from finance_worker.services.savings import Savings

    api, state, sync = integration
    api.firefly_accounts["3"]["name"] = "Savings test"
    api.firefly_accounts["5"] = {
        "type": "asset",
        "active": True,
        "currency_code": "BRL",
        "current_balance": "500",
    }
    api.piggies["9"] = {
        "active": True,
        "currency_code": "BRL",
        "accounts": [{"account_id": "5", "current_amount": "500"}],
    }
    savings = Savings(state, sync.firefly)
    mapping_id = savings.add(
        state.mappings()["bank"],
        "5",
        "9",
        None,
        None,
        [
            {
                "kind": kind,
                "account": "source",
                "direction": direction,
                "description": "^Savings test$",
            }
        ],
    )
    assert mapping_id is not None
    preview = savings.initialize(mapping_id, "2026-05-03", "500", "500", dry=True)
    assert preview["strategy"] == "opening"
    assert savings.mappings()[0]["strategy"] is None
    savings.initialize(mapping_id, "2026-05-03", "500", "500", dry=False)
    api.source["transaction"].update(
        description="Savings test",
        amount=amount,
        type="DEBIT" if amount < 0 else "CREDIT",
    )
    assert sync.run(dry_run=True)["would_import"] == 1
    assert not api.firefly_writes
    api.fail_events = True
    partial = sync.run()
    if expected[3] is not None:
        assert partial["failed_piggy_verification"] == 1
        assert savings.movements()[0]["firefly_group_id"] == "1"
    api.fail_events = False
    restarted = Synchronizer(sync.settings, State(state.db), sync.pluggy, sync.firefly)
    restarted.run(mode="reconcile")
    assert len(api.firefly_writes) == 1
    fields = api.firefly_writes[0]["transactions"][0]
    assert (fields["type"], fields["source_id"], fields["destination_id"]) == expected[:3]
    if expected[3] is not None:
        assert fields["piggy_bank_id"] == 9
        assert savings.movements()[0]["expected_amount"] == expected[3]
        assert savings.movements()[0]["status"] == "confirmed"
        for count, status in (
            (0, "missing_piggy_allocation"),
            (2, "duplicate_piggy_contributions"),
        ):
            api.event_count = count
            assert restarted.run(mode="reconcile")[status] == 1
            assert len(api.firefly_writes) == 1
    else:
        assert "piggy_bank_id" not in fields


def test_missing_investment_access_is_reported(integration):
    _, _, sync = integration
    assert sync.pluggy.investments("item") is None


def test_unmapped_asset_is_never_created(integration):
    api, state, sync = integration
    state.unmap_account("bank")
    assert sync.run()["unmapped_accounts"] == 1
    assert not api.firefly_writes


def test_ambiguous_products_require_review(integration):
    from finance_worker.services.savings import Savings

    api, state, sync = integration
    savings = Savings(state, sync.firefly)
    for target, goal in (("5", "9"), ("6", "10")):
        api.firefly_accounts[target] = {
            "type": "asset",
            "active": True,
            "currency_code": "BRL",
            "current_balance": "0",
        }
        api.piggies[goal] = {
            "active": True,
            "currency_code": "BRL",
            "accounts": [{"account_id": target, "current_amount": "0"}],
        }
        key = savings.add(
            state.mappings()["bank"],
            target,
            goal,
            None,
            None,
            [
                {
                    "kind": "contribution",
                    "account": "source",
                    "direction": "out",
                    "description": "^Example merchant$",
                }
            ],
        )
        assert key is not None
        savings.initialize(key, "2026-05-03", None, None, dry=False)
    assert sync.run()["review"] == 1
    assert state.transactions()["purchase"]["review_reason"] == "ambiguous_savings_movement"
    assert not api.firefly_writes


def test_historical_savings_rows_before_opening_are_excluded(integration):
    from finance_worker.services.savings import Savings

    api, state, sync = integration
    api.firefly_accounts["5"] = {
        "type": "asset",
        "active": True,
        "currency_code": "BRL",
        "current_balance": "25",
    }
    savings = Savings(state, sync.firefly)
    key = savings.add(
        state.mappings()["bank"],
        "5",
        None,
        None,
        None,
        [
            {
                "kind": "contribution",
                "account": "source",
                "direction": "out",
                "description": "^Example merchant$",
            }
        ],
    )
    assert key is not None
    savings.initialize(key, "2026-05-04", "25", None, dry=False)
    assert sync.run()["before_savings_cutover"] == 1
    assert not api.firefly_writes
    with pytest.raises(ValueError, match="uninitialized"):
        savings.initialize(key, "2026-05-01", None, None, dry=False)


def test_native_counterparty_reuses_created_name_across_runs(integration):
    api, _, sync = integration
    sync.run()
    api.source["transactions"] = [
        api.source["transaction"],
        {**api.source["transaction"], "id": "next", "description": "EXAMPLE MERCHANT"},
    ]
    sync.run()
    assert api.firefly_writes[1]["transactions"][0]["destination_id"] == "new-1"


def test_separate_savings_account_requires_evidence_and_deduplicates_both_legs(integration):
    from finance_worker.services.savings import Savings

    api, state, sync = integration
    account = {**api.source["account"], "id": "savings-bank", "subtype": "SAVINGS_ACCOUNT"}
    api.source["accounts"] = [api.source["account"], account]
    api.firefly_accounts["5"] = {
        "active": True,
        "type": "asset",
        "currency_code": "BRL",
        "current_balance": "0",
    }
    state.map_account("savings-bank", "item", "5", None)
    savings = Savings(state, sync.firefly)
    key = savings.add(state.mappings()["bank"], "5", None, "savings-bank", None, [])
    assert key is not None
    savings.initialize(key, "2026-05-03", None, None, dry=False)
    credit = {
        **api.source["transaction"],
        "id": "savings-credit",
        "accountId": "savings-bank",
        "amount": 12.34,
        "type": "CREDIT",
    }
    api.source["transactions"] = [credit]
    assert sync.run()["review"] == 1
    assert not api.firefly_writes

    payment = {"paymentMethod": "PIX", "referenceNumber": "reference-123"}
    credit.update(operationType="PIX", paymentData=payment)
    api.source["transactions"].append(
        {**api.source["transaction"], "operationType": "PIX", "paymentData": payment}
    )
    sync.run()
    sync.run()
    assert len(api.firefly_writes) == 1
    assert state.transactions()["savings-credit"]["canonical_id"] == "purchase"
    assert savings.movements()[0]["status"] == "confirmed"


@pytest.mark.parametrize(
    ("description", "operation", "should_import"),
    [
        ("SALÁRIO RECEBIDO - PORTABILIDADE -", "TED", True),
        ("Bank salary credit", "PORTABILIDADE_SALARIO", True),
        ("TED transfer received", "TED", False),
        ("Transfer for anticipated salary", "TED", False),
    ],
)
def test_confirmed_payroll_portability_credit(integration, description, operation, should_import):
    api, state, sync = integration
    api.source["transaction"].update(
        description=description,
        operationType=operation,
        amount=5000,
        type="CREDIT",
        paymentData={"paymentMethod": "TED"},
    )
    sync.run()
    if should_import:
        fields = api.firefly_writes[0]["transactions"][0]
        assert fields["type"] == "deposit"
        assert fields["destination_id"] == "1"
        assert state.transactions()["purchase"]["status"] == "synced"
    else:
        assert not api.firefly_writes
        assert (
            state.transactions()["purchase"]["review_reason"] == "unmatched_or_ambiguous_movement"
        )


@pytest.mark.parametrize("shared_reference", [True, False])
def test_payroll_portability_does_not_duplicate_an_own_bank_transfer(integration, shared_reference):
    api, state, sync = integration
    api.firefly_accounts["6"] = {"type": "asset", "currency_code": "BRL", "active": True}
    api.source["accounts"] = [
        api.source["account"],
        {**api.source["account"], "id": "payroll-bank", "bankData": None},
    ]
    state.map_account("payroll-bank", "item", "6", None)
    incoming = {
        **api.source["transaction"],
        "description": "SALARIO RECEBIDO - PORTABILIDADE -",
        "operationType": "TED",
        "type": "CREDIT",
        "amount": 5000,
        "paymentData": {"paymentMethod": "TED", "referenceNumber": "sample-reference"},
    }
    outgoing = {
        **incoming,
        "id": "payroll-out",
        "accountId": "payroll-bank",
        "description": "TED sent",
        "type": "DEBIT",
        "amount": -5000,
        "paymentData": {
            "paymentMethod": "TED",
            "referenceNumber": "sample-reference" if shared_reference else None,
        },
    }
    api.source["transactions"] = [incoming, outgoing]
    sync.run()
    if shared_reference:
        assert len(api.firefly_writes) == 1
        assert api.firefly_writes[0]["transactions"][0]["type"] == "transfer"
    else:
        assert not api.firefly_writes
        assert state.transactions()["purchase"]["status"] == "review"


def test_savings_review_rule_holds_redemption_without_a_principal_breakdown(integration):
    from finance_worker.services.savings import Savings

    api, state, sync = integration
    api.firefly_accounts["5"] = {
        "type": "asset",
        "active": True,
        "currency_code": "BRL",
        "current_balance": "0",
    }
    savings = Savings(state, sync.firefly)
    key = savings.add(
        state.mappings()["bank"],
        "5",
        None,
        None,
        None,
        [
            {
                "kind": "review",
                "account": "source",
                "direction": "in",
                "operation": "OUTROS",
                "description": "^Redemption from savings$",
            }
        ],
    )
    assert key is not None
    api.source["transaction"].update(
        description="Redemption from savings",
        operationType="OUTROS",
        amount=510,
        type="CREDIT",
    )
    assert sync.run()["review"] == 1
    assert state.transactions()["purchase"]["review_reason"] == "savings_rule_requires_review"
    assert not api.firefly_writes


@pytest.mark.parametrize("operation", ["PIX", "BOLETO"])
def test_confirmed_external_expense_imports_only_the_approved_source_version(
    integration, operation
):
    from finance_worker.domain.transactions import normalize

    api, state, sync = integration
    original = api.source["transaction"]
    original.update(operationType=operation, amount="-12.34")
    other = {**original, "id": "other", "description": "Another payment"}
    api.source["transactions"] = [original, other]
    sync.run()
    assert not api.firefly_writes
    approval = normalize(original, api.source["account"], sync.zone)
    state.approve_expenses([approval])
    result = sync.run(mode="retry", transaction_id=original["id"], dry_run=True)
    assert result["would_import"] == 1
    assert not api.firefly_writes
    sync.run(mode="retry", transaction_id=original["id"])
    sync.run()
    assert len(api.firefly_writes) == 1
    assert api.firefly_writes[0]["transactions"][0]["type"] == "withdrawal"
    assert state.transactions()[original["id"]]["status"] == "synced"
    assert state.transactions()["other"]["status"] == "review"
    original["amount"] = -24.68
    sync.run()
    assert len(api.firefly_writes) == 1
    assert state.transactions()[original["id"]]["status"] == "review"


@pytest.mark.parametrize(
    ("sender", "sender_document", "expected_name"),
    [
        ("Example Payer", "555.222.333-44", "Example Payer"),
        (None, "555.222.333-44", "Ana de Example"),
        ("Owner", "111.222.333-44", None),
        ("Unverified Sender", None, None),
    ],
)
def test_incoming_pix_uses_external_sender_with_a_card_missing_tax_id(
    integration,
    sender,
    sender_document,
    expected_name,
):
    api, state, sync = integration
    api.source["account"]["taxNumber"] = "111.222.333-44"
    api.source["accounts"] = [
        api.source["account"],
        {
            **api.source["account"],
            "id": "card",
            "taxNumber": None,
            "type": "CREDIT",
            "subtype": "CREDIT_CARD",
        },
    ]
    api.source["transaction"].update(
        description="Pix recebido - Ana de Example",
        operationType="PIX",
        amount=50,
        type="CREDIT",
        merchant={"name": "Enriched merchant"} if sender else None,
        paymentData={
            "paymentMethod": "PIX",
            "payer": {
                "name": sender,
                "documentNumber": {"value": sender_document},
            },
        },
    )
    sync.run()
    sync.run()
    if expected_name:
        assert len(api.firefly_writes) == 1
        fields = api.firefly_writes[0]["transactions"][0]
        assert fields["type"] == "deposit"
        assert fields["source_name"] == expected_name
        assert fields["description"] == "Pix recebido - Ana de Example"
        assert state.transactions()["purchase"]["status"] == "synced"
    else:
        assert not api.firefly_writes
        assert state.transactions()["purchase"]["status"] == "review"
