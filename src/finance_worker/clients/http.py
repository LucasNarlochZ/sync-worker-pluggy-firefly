import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from functools import partial
from math import ceil
from random import uniform
from time import sleep

import httpx

from finance_worker.domain.errors import RemoteError
from finance_worker.domain.transactions import Record


def backoff(attempts: int, base: float, cap: float) -> float:
    delay = min(cap, base * 2 ** min(max(attempts - 1, 0), 20))
    return uniform(delay, min(cap, delay * 1.5))


def _sleep(seconds: float) -> bool:
    sleep(seconds)
    return False


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int
    base: float
    cap: float
    wait: Callable[[float], bool] = _sleep

    def run(self, call: Callable[[], Record | None]) -> Record | None:
        for attempt in range(1, self.attempts + 1):
            try:
                return call()
            except RemoteError as error:
                status = error.status
                if (
                    attempt == self.attempts
                    or (status is not None and status not in (408, 429) and status < 500)
                    or error.retry_after > self.cap
                ):
                    raise
                if self.wait(max(error.retry_after, backoff(attempt, self.base, self.cap))):
                    raise
        raise RuntimeError("Retry policy had no attempts")


def _retry_after(response: httpx.Response) -> int:
    value = response.headers.get("Retry-After", "")
    if value.isascii() and value.isdecimal() and len(value) <= 9:
        return int(value)
    if value:
        try:
            return max(0, ceil((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            pass
    return 60 if response.status_code == 429 else 0


def send(
    http: httpx.Client,
    service: str,
    operation: str,
    method: str,
    url: str | httpx.URL,
    *,
    payload: Record | None = None,
    headers: dict[str, str] | None = None,
    params: dict[str, str | int] | None = None,
    missing_ok: bool = False,
    retry: RetryPolicy | None = None,
) -> Record | None:
    call = partial(
        _send, http, service, operation, method, url, payload, headers, params, missing_ok
    )
    return retry.run(call) if retry is not None else call()


def _send(
    http: httpx.Client,
    service: str,
    operation: str,
    method: str,
    url: str | httpx.URL,
    payload: Record | None,
    headers: dict[str, str] | None,
    params: dict[str, str | int] | None,
    missing_ok: bool,
) -> Record | None:
    write = method in ("POST", "PUT")
    try:
        response = http.request(
            method, url, json=payload, headers=headers, params=params, follow_redirects=False
        )
    except httpx.HTTPError:
        raise RemoteError(service, operation, ambiguous=write) from None
    status = response.status_code
    if status == 404 and missing_ok:
        return None
    if not response.is_success:
        raise RemoteError(
            service,
            operation,
            status,
            retry_after=_retry_after(response),
            ambiguous=write and (status >= 500 or status in (408, 409) or 300 <= status < 400),
        )
    try:
        data = json.loads(response.content, parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except ValueError:
        raise RemoteError(service, operation, ambiguous=write) from None
