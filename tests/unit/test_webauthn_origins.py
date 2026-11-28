"""The relying party comes from configuration: passkeys registered and used
on a configured origin verify; any other origin or RP id is refused."""

import uuid
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from core.foundation.config import WebAuthnSettings
from core.identity.domain.entities import Founder, Passkey
from core.identity.domain.exceptions import AuthenticationFailedError
from core.identity.infrastructure.webauthn_adapter import PyWebAuthnAdapter
from tests.softauthn import SoftAuthenticator

CONFIGS = [
    ("cos.tail1a2b3c.ts.net", "https://cos.tail1a2b3c.ts.net"),
    ("localhost", "http://localhost:8000"),
    ("example.com", "https://app.example.com"),
]
FOUNDER = Founder(display_name="Founder", user_handle=b"h" * 32)


def _settings(rp_id: str, origins: str) -> WebAuthnSettings:
    return WebAuthnSettings(webauthn_rp_id=rp_id, webauthn_origins=origins)


def _register(adapter: PyWebAuthnAdapter, authenticator: SoftAuthenticator) -> Passkey:
    challenge = b"c" * 32
    options = adapter.registration_options(FOUNDER, challenge, [])
    credential_id, public_key, count = adapter.verify_registration(
        authenticator.create(options), challenge
    )
    return Passkey(id=uuid.uuid4(), credential_id=credential_id, public_key=public_key,
                   sign_count=count, label="t", created_at=datetime.now(timezone.utc))


@pytest.mark.parametrize(("rp_id", "origin"), CONFIGS)
def test_register_and_sign_in_on_the_configured_origin(rp_id: str, origin: str) -> None:
    settings = _settings(rp_id, origin)
    adapter = PyWebAuthnAdapter(settings.webauthn_rp_id, "AI-COS", settings.origins)
    authenticator = SoftAuthenticator(rp_id=rp_id, origin=origin)
    passkey = _register(adapter, authenticator)
    options = adapter.authentication_options(b"d" * 32, [passkey.credential_id])
    assert options["rpId"] == rp_id
    assert adapter.verify_authentication(authenticator.get(options), b"d" * 32, passkey) == 1


def test_a_passkey_from_the_old_localhost_origin_fails_on_the_new_one() -> None:
    old = PyWebAuthnAdapter("localhost", "AI-COS", ["http://localhost:8000"])
    phone = SoftAuthenticator(rp_id="localhost", origin="http://localhost:8000")
    passkey = _register(old, phone)
    new = PyWebAuthnAdapter("cos.tail1a2b3c.ts.net", "AI-COS", ["https://cos.tail1a2b3c.ts.net"])
    options = new.authentication_options(b"e" * 32, [passkey.credential_id])
    with pytest.raises(AuthenticationFailedError):
        new.verify_authentication(phone.get(options), b"e" * 32, passkey)


def test_an_assertion_from_another_origin_is_refused() -> None:
    adapter = PyWebAuthnAdapter("cos.tail1a2b3c.ts.net", "AI-COS", ["https://cos.tail1a2b3c.ts.net"])
    phone = SoftAuthenticator("cos.tail1a2b3c.ts.net", "https://cos.tail1a2b3c.ts.net")
    passkey = _register(adapter, phone)
    options = adapter.authentication_options(b"f" * 32, [passkey.credential_id])
    assert adapter.verify_authentication(phone.get(options), b"f" * 32, passkey) == 1
    # The same key and credential, but the browser reports a different origin.
    phone.origin = "https://evil.example"
    with pytest.raises(AuthenticationFailedError):
        adapter.verify_authentication(phone.get(options), b"f" * 32, passkey)


@pytest.mark.parametrize(("rp_id", "origins"), [
    ("cos.tail1a2b3c.ts.net", "https://other.tail1a2b3c.ts.net"),  # origin outside the RP
    ("cos.tail1a2b3c.ts.net", "http://cos.tail1a2b3c.ts.net"),     # http off localhost
    ("https://cos.example.com", "https://cos.example.com"),        # RP id with a scheme
    ("example.com", "https://app.example.com/path"),               # not an origin
    ("example.com", " , "),                                        # empty list
])
def test_misconfiguration_fails_at_start_up(rp_id: str, origins: str) -> None:
    with pytest.raises(ValidationError):
        _settings(rp_id, origins)


def test_several_origins_under_one_rp() -> None:
    settings = _settings("example.com", "https://example.com, https://app.example.com/")
    assert settings.origins == ["https://example.com", "https://app.example.com"]
