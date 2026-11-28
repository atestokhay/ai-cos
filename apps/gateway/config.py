"""Gateway settings. All secrets are SecretStr; never logged."""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    # Optional: without it the gateway still serves governance, approvals and
    # tools, and model calls fail with provider_not_configured.
    deepseek_api_key: SecretStr | None = None
    deepseek_base_url: str = Field(default="https://api.deepseek.com")
    deepseek_timeout_seconds: float = Field(default=120.0, gt=0)

    # Header name and value for internal service-to-service authentication.
    internal_secret: SecretStr = Field(min_length=1)

    circuit_breaker_failure_threshold: int = Field(default=5, gt=0)
    circuit_breaker_cooldown_seconds: float = Field(default=60.0, gt=0)

    # Web Push (RFC 8292). Generate with `python -m apps.gateway.admin vapid-keys`.
    # Without a private key, push is off and the rest of the gateway runs.
    vapid_private_key: SecretStr | None = None
    # mailto: or https: contact for push services; defaults to the PWA origin.
    vapid_subject: str | None = None

    # Company and product account credentials (core/credentials). A missing
    # file means no account is connected.
    credentials_file: str = Field(
        default="/run/aicos/credentials.json", min_length=1,
        validation_alias="AICOS_CREDENTIALS_FILE",
    )

    # Identifies the pricing snapshot used to calculate costs.
    price_table_version: str = Field(default="v1", min_length=1)
