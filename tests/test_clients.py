import unittest
from decimal import Decimal


class ClientTests(unittest.TestCase):
    def test_renewal_and_cursor_preserve_decimal(self):
        import httpx

        from finance_worker.clients.pluggy import Pluggy

        requests = []

        def send(request):
            requests.append(request)
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": f"key-{len(requests)}"})
            if request.headers["X-API-KEY"] == "key-1":
                return httpx.Response(401)
            if "cursor" in request.url.params:
                return httpx.Response(200, json={"results": [], "next": None})
            return httpx.Response(
                200,
                content=(
                    b'{"results":[{"accountId":"bank","amount":0.123456789123456789}],'
                    b'"next":"?accountId=bank&cursor=abc"}'
                ),
            )

        with httpx.Client(transport=httpx.MockTransport(send)) as http:
            rows = list(Pluggy(http, "client", "secret").transactions("bank"))
        self.assertEqual(rows[0]["amount"], Decimal("0.123456789123456789"))
        self.assertEqual(len(requests), 5)

    def test_rejects_untrusted_pagination_and_redirect(self):
        import httpx

        from finance_worker.clients.pluggy import Pluggy
        from finance_worker.domain.errors import RemoteError

        cursor = None

        def send(request):
            self.assertEqual(request.url.host, "api.pluggy.ai")
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "token"})
            if cursor:
                return httpx.Response(200, json={"results": [], "next": cursor})
            return httpx.Response(302, headers={"Location": "https://evil.example/"})

        with httpx.Client(transport=httpx.MockTransport(send), follow_redirects=True) as http:
            client = Pluggy(http, "client", "secret")
            with self.assertRaises(RemoteError):
                list(client.transactions("bank"))
            for bad in (
                "http://api.pluggy.ai/v2/transactions",
                "https://api.pluggy.ai@evil.example/v2/transactions",
                "?accountId=other&after=new",
            ):
                cursor = bad
                with self.assertRaises(RemoteError):
                    list(client.transactions("bank"))

    def test_firefly_serialization_and_exact_search(self):
        import json

        import httpx

        from finance_worker.clients.firefly import Firefly

        def send(request):
            self.assertEqual(request.headers["Authorization"], "Bearer token")
            data = {
                "id": "8",
                "attributes": {
                    "transactions": [{"transaction_journal_id": "9", "external_id": "pluggy:entry"}]
                },
            }
            if request.method == "POST":
                body = json.loads(request.content)
                self.assertIs(body["apply_rules"], True)
                self.assertIs(body["error_if_duplicate_hash"], False)
                self.assertEqual(body["transactions"][0]["amount"], "1.23")
                return httpx.Response(201, json={"data": data})
            self.assertEqual(request.url.params["query"], 'external_id_is:"pluggy:entry"')
            return httpx.Response(200, json={"data": [data], "links": {"next": None}})

        with httpx.Client(transport=httpx.MockTransport(send)) as http:
            firefly = Firefly(http, "https://firefly.test", "token")
            self.assertEqual(
                firefly.create_transaction(
                    {"amount": "1.23", "external_id": "pluggy:entry"}
                ).journal_id,
                "9",
            )
            self.assertEqual(firefly.find_external("pluggy:entry")[0].group_id, "8")

    def test_firefly_accounts_follow_pagination_metadata_without_trusting_links(self):
        import httpx

        from finance_worker.clients.firefly import Firefly

        def send(request):
            self.assertEqual(request.url.host, "firefly.test")
            page = request.url.params["page"]
            return httpx.Response(
                200,
                json={
                    "data": [{"id": page, "attributes": {"type": "asset"}}],
                    "meta": {"pagination": {"current_page": int(page), "total_pages": 2}},
                    "links": {"self": "https://untrusted.test/"},
                },
            )

        with httpx.Client(transport=httpx.MockTransport(send)) as http:
            firefly = Firefly(http, "https://firefly.test", "token")
            self.assertEqual([entry["id"] for entry in firefly.accounts()], ["1", "2"])
