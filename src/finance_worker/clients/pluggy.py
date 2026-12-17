from collections.abc import Iterator
from datetime import date
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import httpx

from finance_worker.clients.http import RetryPolicy, send
from finance_worker.domain.errors import RemoteError
from finance_worker.domain.transactions import Record, identifier

BASE = "https://api.pluggy.ai"
PATH = "/v2/transactions"


def transaction_url(value: str, account_id: str) -> httpx.URL:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.netloc not in ("api.pluggy.ai", "api.pluggy.ai:443")
        or parsed.path != PATH
        or parsed.fragment
    ):
        raise ValueError("Untrusted Pluggy transaction URL")
    url = httpx.URL(value)
    if url.params.get_list("accountId") != [account_id]:
        raise ValueError("Pluggy transaction URL account mismatch")
    return url


class Pluggy:
    def __init__(
        self,
        http: httpx.Client,
        client_id: str,
        client_secret: str,
        retry: RetryPolicy | None = None,
    ):
        self.http = http
        self.retry = retry
        self.client_id = client_id
        self.client_secret = client_secret
        self.key = ""
        self.expires = 0.0
        self.auth_lock = Lock()

    def authenticate(self, rejected_key: str | None = None) -> str:
        with self.auth_lock:
            if self.key and monotonic() < self.expires and self.key != rejected_key:
                return self.key
            data = send(
                self.http,
                "Pluggy",
                "authenticate",
                "POST",
                f"{BASE}/auth",
                payload={"clientId": self.client_id, "clientSecret": self.client_secret},
                retry=self.retry,
            )
            if not data or not isinstance(data.get("apiKey"), str) or not data["apiKey"]:
                raise RemoteError("Pluggy", "authenticate")
            self.key = data["apiKey"]
            self.expires = monotonic() + 6900
            return self.key

    def _get(self, url: str | httpx.URL, *, missing_ok: bool = False) -> Record | None:
        key = self.authenticate()
        try:
            return send(
                self.http,
                "Pluggy",
                "read",
                "GET",
                url,
                headers={"X-API-KEY": key},
                missing_ok=missing_ok,
                retry=self.retry,
            )
        except RemoteError as error:
            if error.status != 401:
                raise
        key = self.authenticate(rejected_key=key)
        return send(
            self.http,
            "Pluggy",
            "read",
            "GET",
            url,
            headers={"X-API-KEY": key},
            missing_ok=missing_ok,
            retry=self.retry,
        )

    def item(self, item_id: str) -> Record | None:
        return self._get(f"{BASE}/items/{identifier(item_id)}", missing_ok=True)

    def investments(self, item_id: str) -> list[Record] | None:
        try:
            return self._item_collection("investments", item_id)
        except RemoteError as error:
            if error.status in (403, 404, 405, 501):
                return None
            raise

    def accounts(self, item_id: str) -> list[Record]:
        return self._item_collection("accounts", item_id)

    def _item_collection(self, resource: str, item_id: str) -> list[Record]:
        item_id = identifier(item_id)
        accounts = []
        page = 1
        while True:
            url = httpx.URL(f"{BASE}/{resource}", params={"itemId": item_id, "page": page})
            data = self._get(url) or {}
            rows = data.get("results")
            count = data.get("totalPages", 1)
            if not isinstance(rows, list) or not isinstance(count, int) or count > 10000:
                raise RemoteError("Pluggy", f"list {resource}")
            for row in rows:
                if not isinstance(row, dict) or row.get("itemId") != item_id:
                    raise RemoteError("Pluggy", f"validate {resource} ownership")
                identifier(row.get("id"))
                accounts.append(row)
            if page >= count:
                return accounts
            if not rows:
                raise RemoteError("Pluggy", f"paginate {resource}")
            page += 1

    def transactions(self, account_id: str, since: date | None = None) -> Iterator[Record]:
        params = {"accountId": identifier(account_id)}
        if since:
            params["dateFrom"] = since.isoformat()
        url = httpx.URL(f"{BASE}{PATH}", params=params)
        return self._pages(url, account_id)

    def _pages(self, url: httpx.URL, account_id: str) -> Iterator[Record]:
        seen = set()
        while True:
            if url in seen or len(seen) >= 10000:
                raise RemoteError("Pluggy", "paginate transactions")
            seen.add(url)
            data = self._get(url) or {}
            rows = data.get("results")
            if not isinstance(rows, list) or "next" not in data:
                raise RemoteError("Pluggy", "read transaction page")
            for row in rows:
                if not isinstance(row, dict) or row.get("accountId") != account_id:
                    raise RemoteError("Pluggy", "validate transaction ownership")
                yield row
            cursor = data["next"]
            if cursor is None:
                return
            if not isinstance(cursor, str) or not cursor:
                raise RemoteError("Pluggy", "paginate transactions")
            candidate = f"{BASE}{PATH}{cursor}" if cursor.startswith("?") else cursor
            try:
                url = transaction_url(candidate, account_id)
            except ValueError:
                raise RemoteError("Pluggy", "validate transaction pagination URL") from None
