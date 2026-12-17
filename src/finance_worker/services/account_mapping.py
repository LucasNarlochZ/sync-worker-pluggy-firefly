from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from finance_worker.domain.transactions import Record, mapping, timestamp

ASSETS = {"asset", "asset account"}
LIABILITIES = {"debt", "loan", "mortgage", "liability", "liabilities"}
MANUAL_STATUSES = {"LOGIN_ERROR", "WAITING_USER_INPUT", "WAITING_USER_ACTION"}
MANUAL_EXECUTIONS = {
    "USER_AUTHORIZATION_PENDING",
    "USER_AUTHORIZATION_ERROR",
    "USER_AUTHORIZATION_EXPIRED",
    "INVALID_CREDENTIALS",
    "CONSENT_EXPIRED",
    "CONSENT_REVOKED",
}


def item_health(item: Record | None) -> str:
    if item is None:
        return "missing_or_inactive"
    expiration = item.get("consentExpiresAt")
    if expiration is not None:
        if not isinstance(expiration, str):
            return "invalid_expiration"
        try:
            if timestamp(expiration, ZoneInfo("UTC")) <= datetime.now(UTC):
                return "authorization_expired"
        except ValueError:
            return "invalid_expiration"
    status = item.get("status")
    execution = item.get("executionStatus")
    if execution == "USER_AUTHORIZATION_EXPIRED":
        return "authorization_expired"
    if (
        status in MANUAL_STATUSES
        or execution in MANUAL_EXECUTIONS
        or item.get("hasResourcesPendingAuthorization") is True
    ):
        return "manual_action"
    if status == "UPDATED" and execution in (None, "SUCCESS"):
        return "authorized"
    if status == "UPDATING":
        return "updating"
    if execution == "PARTIAL_SUCCESS":
        return "partial_sync"
    return "source_error"


def target_type(target: Record) -> str:
    return str(mapping(target.get("attributes")).get("type", "")).lower()


def compatible_account(source: Record, target: Record | None) -> bool:
    if target is None:
        return False
    attrs = mapping(target.get("attributes"))
    if attrs.get("active") is not True or attrs.get("currency_code") != source.get("currencyCode"):
        return False
    if source.get("subtype") == "CREDIT_CARD":
        return (
            source.get("type") == "CREDIT"
            and target_type(target) in ASSETS
            and attrs.get("account_role") == "ccAsset"
        )
    if source.get("type") == "BANK":
        return target_type(target) in ASSETS and attrs.get("account_role") != "ccAsset"
    return source.get("type") == "CREDIT" and target_type(target) in LIABILITIES
