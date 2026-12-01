import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# <project root>/.env for local runs; Docker passes real environment variables.
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


SERVICE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class ServiceEntry(BaseModel):
    """One downstream service, as written in DOWNSTREAM_SERVICES."""

    model_config = ConfigDict(extra="forbid")

    url: str
    # Seconds. When missing, DOWNSTREAM_TIMEOUT is used.
    timeout: float | None = Field(default=None, gt=0, le=120)

    @field_validator("url")
    @classmethod
    def url_is_a_plain_http_base_url(cls, value: str) -> str:
        value = value.strip()
        try:
            parts = urlsplit(value)
            hostname = parts.hostname
            _ = parts.port  # reading the port raises ValueError for a bad one
        except ValueError:
            raise ValueError("not a valid URL") from None
        if parts.scheme not in ("http", "https") or not hostname:
            raise ValueError("must start with http:// or https:// and include a host")
        if parts.username or parts.password:
            raise ValueError("must not contain a username or password")
        if parts.query or parts.fragment or "?" in value or "#" in value:
            raise ValueError("must not contain a query string or fragment")
        return value.rstrip("/")


class Settings(BaseSettings):
    """All configuration in one place, validated when the app starts."""

    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    secret_key: str = Field(min_length=1)
    database_url: str
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: str | None = None
    # Kept so existing .env files keep working. Same as
    # DOWNSTREAM_SERVICES='{"hello": "<url>"}'.
    downstream_hello_url: str | None = None
    # JSON object: {"name": {"url": "http://host:port", "timeout": 5}, ...}.
    # A plain string is shorthand for {"url": "<string>"}.
    downstream_services: dict[str, ServiceEntry] = {}
    downstream_timeout: float = 10.0
    # Circuit breaker: after this many failed requests in a row the service is
    # skipped for `circuit_recovery_seconds`, then one trial request is allowed.
    circuit_failure_threshold: int = Field(default=5, ge=1)
    circuit_recovery_seconds: float = Field(default=30.0, gt=0)
    # Total attempts for a GET (1 = no retries). Other methods are never retried.
    retry_max_attempts: int = Field(default=3, ge=1, le=5)
    retry_backoff_seconds: float = Field(default=0.1, ge=0)
    # How long a refresh token (a login session) stays valid, in days. Every
    # refresh issues a new token, so an active session keeps going.
    refresh_token_days: int = Field(default=7, ge=1, le=90)
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    sql_echo: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # When set, /metrics requires `Authorization: Bearer <token>`.
    metrics_token: str | None = None

    @field_validator("downstream_services", mode="before")
    @classmethod
    def accept_plain_urls(cls, value):
        if isinstance(value, dict):
            return {
                name: {"url": entry} if isinstance(entry, str) else entry
                for name, entry in value.items()
            }
        return value

    @model_validator(mode="after")
    def service_names_are_safe(self):
        # Names end up in URLs and metric labels, so keep them boring.
        for name in self.downstream_services:
            if not SERVICE_NAME_PATTERN.match(name):
                raise ValueError(
                    f"invalid service name {name!r}: use 1-32 lowercase letters, digits or hyphens"
                )
        return self

    @property
    def services(self) -> dict[str, ServiceEntry]:
        """All registered downstream services, including the legacy hello setting."""
        registry = dict(self.downstream_services)
        if self.downstream_hello_url and "hello" not in registry:
            registry["hello"] = ServiceEntry(url=self.downstream_hello_url)
        return registry

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
