from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from finance_worker.domain.transactions import identifier


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    pluggy_client_id: str = ""
    pluggy_client_secret: SecretStr = SecretStr("")
    pluggy_item_ids: str = ""
    firefly_base_url: str = ""
    firefly_access_token: SecretStr = SecretStr("")
    firefly_expense_account_id: str = ""
    firefly_revenue_account_id: str = ""
    database_url: str = "sqlite:///./data/finance.db"
    discord_webhook_url: SecretStr = SecretStr("")
    reconciliation_interval_hours: Annotated[float, Field(gt=0, le=720)] = 24
    sync_interval_minutes: Annotated[float, Field(gt=0, le=10080)] = 60
    max_retry_attempts: Annotated[int, Field(ge=1, le=20)] = 5
    retry_base_delay_seconds: Annotated[float, Field(gt=0, le=300)] = 2
    retry_max_delay_seconds: Annotated[float, Field(gt=0, le=300)] = 60
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    timezone: str = "America/Sao_Paulo"

    @model_validator(mode="after")
    def valid_retry_delays(self) -> Self:
        if self.retry_base_delay_seconds > self.retry_max_delay_seconds:
            raise ValueError("The retry base delay must not exceed the maximum delay")
        return self

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError:
            raise ValueError("Expected an IANA timezone") from None
        return value

    @field_validator("firefly_base_url")
    @classmethod
    def valid_firefly_url(cls, value: str) -> str:
        if value:
            url = urlsplit(value)
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ValueError("Expected a Firefly III base URL")
            value = value.rstrip("/").removesuffix("/api/v1")
        return value

    @field_validator("discord_webhook_url")
    @classmethod
    def valid_discord_url(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if raw:
            url = urlsplit(raw)
            parts = url.path.split("/")
            if (
                url.scheme != "https"
                or url.netloc != "discord.com"
                or len(parts) != 5
                or parts[:3] != ["", "api", "webhooks"]
                or not parts[3].isascii()
                or not parts[3].isdigit()
                or not parts[4]
                or url.query
                or url.fragment
            ):
                raise ValueError("Expected an HTTPS Discord webhook URL")
        return value

    @field_validator("pluggy_item_ids")
    @classmethod
    def valid_items(cls, value: str) -> str:
        for item in value.split(","):
            if item.strip():
                identifier(item.strip())
        return value

    @field_validator("firefly_expense_account_id", "firefly_revenue_account_id")
    @classmethod
    def valid_counterpart(cls, value: str) -> str:
        if value and (not value.isascii() or not value.isdecimal()):
            raise ValueError("Expected a numeric Firefly III account ID")
        return value

    @property
    def item_ids(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(item.strip() for item in self.pluggy_item_ids.split(",") if item.strip())
        )

    def require_pluggy(self) -> None:
        if not (
            self.pluggy_client_id and self.pluggy_client_secret.get_secret_value() and self.item_ids
        ):
            raise ValueError("Configure PLUGGY_CLIENT_ID, PLUGGY_CLIENT_SECRET and PLUGGY_ITEM_IDS")

    def require_firefly(self) -> None:
        if not (self.firefly_base_url and self.firefly_access_token.get_secret_value()):
            raise ValueError("Configure FIREFLY_BASE_URL and FIREFLY_ACCESS_TOKEN")
