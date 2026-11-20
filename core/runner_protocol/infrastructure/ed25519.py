"""Ed25519 request signing (cryptography). The private key exists only in the
gateway; the Runner holds the public key (architecture §4.3)."""

import base64
import secrets
import time
from collections.abc import Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from core.runner_protocol.domain.signing import (
    HEADER_KEY_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    ReplayGuard,
    SignatureRejected,
    canonical_string,
)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def generate_keys() -> tuple[str, str]:
    """(private, public) raw Ed25519 keys, base64url."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _b64(private), _b64(public)


class RequestSigner:
    def __init__(self, key_id: str, private_key: str, clock=time.time) -> None:
        self._key_id = key_id
        self._key = Ed25519PrivateKey.from_private_bytes(_unb64(private_key))
        self._clock = clock

    def headers(self, method: str, path: str, body: bytes) -> dict[str, str]:
        timestamp = int(self._clock())
        nonce = secrets.token_urlsafe(24)
        signature = self._key.sign(canonical_string(method, path, timestamp, nonce, body))
        return {HEADER_KEY_ID: self._key_id, HEADER_TIMESTAMP: str(timestamp),
                HEADER_NONCE: nonce, HEADER_SIGNATURE: _b64(signature)}


class RequestVerifier:
    """Accepts only requests signed by a configured gateway key, fresh and
    never seen before. Signature first, so unsigned traffic cannot fill the
    nonce cache."""

    def __init__(self, public_keys: Mapping[str, str], guard: ReplayGuard) -> None:
        self._keys = {kid: Ed25519PublicKey.from_public_bytes(_unb64(k)) for kid, k in public_keys.items()}
        self._guard = guard

    def verify(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> str:
        lower = {k.lower(): v for k, v in headers.items()}
        key_id = lower.get(HEADER_KEY_ID.lower(), "")
        key = self._keys.get(key_id)
        try:
            timestamp = int(lower.get(HEADER_TIMESTAMP.lower(), ""))
            nonce = lower[HEADER_NONCE.lower()]
            signature = _unb64(lower[HEADER_SIGNATURE.lower()])
        except (KeyError, ValueError):
            raise SignatureRejected("missing or malformed signature headers") from None
        if key is None:
            raise SignatureRejected("unknown key")
        try:
            key.verify(signature, canonical_string(method, path, timestamp, nonce, body))
        except InvalidSignature:
            raise SignatureRejected("bad signature") from None
        self._guard.check(timestamp, nonce)
        return key_id
