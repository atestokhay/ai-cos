"""Environment-based settings. Values come only from the process environment."""

from urllib.parse import urlsplit

from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppEnv(StrEnum):
    DEVELOPMENT = "development"
    PRODUCTION = "production"


class _EnvSettings(BaseSettings):
    # hide_input_in_errors keeps secret values out of validation error text.
    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )


class DatabaseSettings(_EnvSettings):
    """Connection settings. Each process receives only its own role's credentials."""

    db_host: str = Field(min_length=1)
    db_port: int = Field(default=5432, gt=0, le=65535)
    db_name: str = Field(min_length=1)
    db_user: str = Field(min_length=1)
    db_password: SecretStr = Field(min_length=1)
    db_pool_size: int = Field(default=5, gt=0)
    db_pool_timeout_seconds: float = Field(default=3.0, gt=0)
    db_connect_timeout_seconds: int = Field(default=3, ge=2)


class ApiSettings(_EnvSettings):
    app_env: AppEnv
    app_debug: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @model_validator(mode="after")
    def _forbid_debug_in_production(self) -> Self:
        if self.app_env is AppEnv.PRODUCTION and self.app_debug:
            raise ValueError("APP_DEBUG must not be enabled in production")
        return self

    @property
    def api_docs_enabled(self) -> bool:
        return self.app_env is not AppEnv.PRODUCTION


class WebAuthnSettings(_EnvSettings):
    """Relying party for passkeys. The API (sign-in) and the gateway (step-up)
    must use the same values: the RP id is the site's host name and the origins
    are the exact URLs the PWA is served from."""

    webauthn_rp_id: str = Field(min_length=1)
    webauthn_rp_name: str = Field(default="AI-COS", min_length=1)
    # Comma-separated, e.g. "https://cos.example.com" or "http://localhost:8000".
    webauthn_origins: str = Field(min_length=1)

    @property
    def origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.webauthn_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _origins_belong_to_the_rp(self) -> Self:
        """Fail at start-up, not at the first passkey prompt: browsers refuse a
        relying party whose id is not the origin's host (or a parent of it),
        and WebAuthn needs HTTPS except on localhost."""
        rp_id = self.webauthn_rp_id.strip().lower()
        if "/" in rp_id or ":" in rp_id:
            raise ValueError("WEBAUTHN_RP_ID is a host name, without scheme or port")
        if not self.origins:
            raise ValueError("WEBAUTHN_ORIGINS needs at least one origin")
        for origin in self.origins:
            parsed = urlsplit(origin)
            host = (parsed.hostname or "").lower()
            if parsed.scheme not in ("https", "http") or not host or parsed.path:
                raise ValueError(f"WEBAUTHN_ORIGINS entry '{origin}' is not scheme://host[:port]")
            if host != rp_id and not host.endswith("." + rp_id):
                raise ValueError(f"origin '{origin}' does not belong to WEBAUTHN_RP_ID '{rp_id}'")
            if parsed.scheme == "http" and host != "localhost":
                raise ValueError(f"origin '{origin}' must use https (only localhost may use http)")
        return self
