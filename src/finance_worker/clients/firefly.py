import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx

from finance_worker.clients.http import RetryPolicy, send
from finance_worker.domain.errors import RemoteError
from finance_worker.domain.transactions import Record, identifier, mapping


@dataclass(frozen=True, slots=True)
class Journal:
    group_id: str
    journal_id: str
    fields: Record
    split_count: int


class Firefly:
    def __init__(
        self, http: httpx.Client, base_url: str, token: str, retry: RetryPolicy | None = None
    ):
        self.http = http
        self.retry = retry
        self.base = base_url.rstrip("/") + "/api/v1"
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _request(
        self,
        method: str,
        path: str,
        payload: Record | None = None,
        params: dict[str, str | int] | None = None,
        *,
        missing_ok: bool = False,
    ) -> Record | None:
        return send(
            self.http,
            "Firefly III",
            f"{method} {path.split('/')[0]}",
            method,
            f"{self.base}/{path}",
            payload=payload,
            headers=self.headers,
            params=params,
            missing_ok=missing_ok,
            retry=self.retry if method == "GET" else None,
        )

    def _pages(self, path: str, **params: str) -> Iterator[Record]:
        for page in range(1, 10001):
            data = self._request("GET", path, params={**params, "limit": 100, "page": page}) or {}
            rows = data.get("data")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise RemoteError("Firefly III", "read collection")
            yield from rows
            pagination = mapping(mapping(data.get("meta")).get("pagination"))
            total = pagination.get("total_pages")
            links = mapping(data.get("links"))
            if isinstance(total, int) and pagination.get("current_page") == page:
                if page >= total:
                    return
            elif "next" not in links:
                raise RemoteError("Firefly III", "read pagination")
            elif not links["next"]:
                return
            if not rows:
                break
        raise RemoteError("Firefly III", "paginate collection")

    def verify(self) -> None:
        self._entity(self._request("GET", "about/user"))

    @staticmethod
    def _entity(data: Record | None, *, write: bool = False) -> Record:
        if not data or not isinstance(data.get("data"), dict):
            raise RemoteError("Firefly III", "read entity", ambiguous=write)
        return data["data"]

    def accounts(self, kind: str = "all") -> Iterator[Record]:
        return self._pages("accounts", type=kind)

    def account_transactions(self, account_id: str) -> Iterator[Record]:
        return self._pages(f"accounts/{identifier(account_id)}/transactions")

    def piggy_banks(self) -> Iterator[Record]:
        return self._pages("piggy-banks")

    def piggy_bank(self, piggy_id: str) -> Record | None:
        data = self._request("GET", f"piggy-banks/{identifier(piggy_id)}", missing_ok=True)
        return self._entity(data) if data is not None else None

    def piggy_events(self, piggy_id: str) -> Iterator[Record]:
        return self._pages(f"piggy-banks/{identifier(piggy_id)}/events")

    def account(self, account_id: str) -> Record | None:
        data = self._request("GET", f"accounts/{identifier(account_id)}", missing_ok=True)
        return self._entity(data) if data is not None else None

    def create_account(self, payload: Record) -> Record:
        return self._entity(self._request("POST", "accounts", payload), write=True)

    def categories(self) -> Iterator[Record]:
        return self._pages("categories")

    @staticmethod
    def _journals(group: Record, *, write: bool = False) -> list[Journal]:
        try:
            entries: Any = group["attributes"]["transactions"]
            if not isinstance(entries, list) or not entries:
                raise ValueError
            group_id = identifier(group["id"])
            return [
                Journal(group_id, identifier(row["transaction_journal_id"]), row, len(entries))
                for row in entries
            ]
        except (KeyError, TypeError, ValueError):
            raise RemoteError("Firefly III", "read transaction journal", ambiguous=write) from None

    def transaction(self, group_id: str) -> list[Journal]:
        data = self._request("GET", f"transactions/{identifier(group_id)}", missing_ok=True)
        return [] if data is None else self._journals(self._entity(data))

    def find_external(self, external_id: str) -> list[Journal]:
        if not re.fullmatch(r"pluggy:[a-zA-Z0-9_-]{1,128}", external_id):
            raise ValueError("Invalid external identifier")
        matches = {}
        for group in self._pages("search/transactions", query=f'external_id_is:"{external_id}"'):
            for journal in self._journals(group):
                if journal.fields.get("external_id") == external_id:
                    matches[(journal.group_id, journal.journal_id)] = journal
        return list(matches.values())

    def create_transaction(self, fields: Record) -> Journal:
        data = self._request(
            "POST",
            "transactions",
            {
                "apply_rules": True,
                "error_if_duplicate_hash": False,
                "transactions": [fields],
            },
        )
        journals = self._journals(self._entity(data, write=True), write=True)
        if len(journals) != 1 or journals[0].fields.get("external_id") != fields.get("external_id"):
            raise RemoteError("Firefly III", "confirm created journal", ambiguous=True)
        return journals[0]

    def update_transaction(self, journal: Journal, fields: Record) -> Journal:
        body = {
            "apply_rules": False,
            "transactions": [{"transaction_journal_id": journal.journal_id, **fields}],
        }
        path = f"transactions/{identifier(journal.group_id)}"
        data = self._request("PUT", path, body)
        journals = self._journals(self._entity(data, write=True), write=True)
        if len(journals) != 1 or journals[0].journal_id != journal.journal_id:
            raise RemoteError("Firefly III", "confirm updated journal", ambiguous=True)
        return journals[0]
