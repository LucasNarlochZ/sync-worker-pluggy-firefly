import unittest
from decimal import Decimal
from zoneinfo import ZoneInfo


def account(account_id="bank", kind="BANK", subtype="CHECKING_ACCOUNT"):
    return {
        "id": account_id,
        "itemId": "item",
        "type": kind,
        "subtype": subtype,
        "currencyCode": "BRL",
        "taxNumber": "111.222.333-44",
    }


def transaction(tx_id="purchase", account_id="bank", amount="-0.123456789123456789", **fields):
    return {
        "id": tx_id,
        "accountId": account_id,
        "amount": amount,
        "description": "Example statement entry",
        "currencyCode": "BRL",
        "date": "2026-05-03T12:00:00.000Z",
        "status": "POSTED",
        **fields,
    }


class NormalizationTests(unittest.TestCase):
    def test_amount_is_exact_and_card_sign_is_reversed(self):
        from finance_worker.domain.transactions import normalize

        bank = normalize(transaction(type="DEBIT"), account(), ZoneInfo("UTC"))
        card = normalize(
            transaction(account_id="card", amount="10.25", type="DEBIT"),
            account("card", "CREDIT", "CREDIT_CARD"),
            ZoneInfo("UTC"),
        )
        self.assertEqual(bank.amount, Decimal("0.123456789123456789"))
        self.assertEqual(bank.direction, "out")
        self.assertEqual(card.direction, "out")

    def test_card_payment_and_refund_are_distinct(self):
        from finance_worker.domain.transactions import normalize

        card = account("card", "CREDIT", "CREDIT_CARD")
        payment = transaction(
            account_id="card", amount="-10.25", type="CREDIT", operationType="PAGAMENTO_FATURA"
        )
        refund = {**payment, "operationType": "ESTORNO"}
        self.assertEqual(normalize(payment, card, ZoneInfo("UTC")).movement, "card_bill")
        self.assertEqual(normalize(refund, card, ZoneInfo("UTC")).movement, "ordinary")

    def test_unique_transfer_with_matching_reference(self):
        from finance_worker.domain.transactions import normalize
        from finance_worker.domain.transfers import match_transfers

        first = account()
        second = account("other")
        zone = ZoneInfo("UTC")
        out = normalize(
            transaction(
                "out",
                type="DEBIT",
                amount="-20",
                operationType="PIX",
                paymentData={"referenceNumber": "ref-12345"},
            ),
            first,
            zone,
        )
        incoming = normalize(
            transaction(
                "in",
                "other",
                "20",
                type="CREDIT",
                operationType="PIX",
                paymentData={"referenceNumber": "ref-12345"},
            ),
            second,
            zone,
        )
        mappings = {"bank": "1", "other": "2"}
        accounts = {"bank": first, "other": second}
        self.assertEqual(
            match_transfers([out, incoming], accounts, mappings), {"out": "in", "in": "out"}
        )
        duplicate = normalize(
            transaction(
                "in2",
                "other",
                "20",
                type="CREDIT",
                operationType="PIX",
                paymentData={"referenceNumber": "ref-12345"},
            ),
            second,
            zone,
        )
        self.assertEqual(match_transfers([out, incoming, duplicate], accounts, mappings), {})
