"""Web Push sender (RFC 8030 delivery, RFC 8291 aes128gcm encryption, RFC 8292
VAPID). Encryption uses http-ece (MIT); VAPID is an ES256 JWT signed with
`cryptography`; delivery uses httpx. pywebpush and py-vapid were not used:
both are MPL-2.0, which the project's licence policy does not accept without
a founder decision, and pywebpush would add aiohttp and requests.

Holds the VAPID private key: runs only in the gateway.

NOT VERIFIED against a real push service: there is no HTTPS origin yet
(ADR-0008, overnight C). Tests decrypt what it sends.
"""

import base64
import json
import logging
import os
import time
from urllib.parse import urlsplit

import http_ece
import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from core.notifications.application.ports import DeliveryResult, Subscription
from core.notifications.domain.notifications import (
    NOTIFICATION_TTL,
    URGENCY,
    Notification,
    endpoint_allowed,
)

_log = logging.getLogger(__name__)

_VAPID_LIFETIME_SECONDS = 12 * 3600  # RFC 8292: at most 24 hours


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def generate_vapid_keys() -> tuple[str, str]:
    """(private, public): the raw P-256 scalar and the uncompressed point,
    base64url — the forms browsers use for applicationServerKey."""
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_numbers().private_value.to_bytes(32, "big")
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return b64url(private), b64url(public)


def vapid_private_key(value: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(unb64url(value), "big"), ec.SECP256R1())


def vapid_public_key(key: ec.EllipticCurvePrivateKey) -> str:
    return b64url(key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


def vapid_jwt(key: ec.EllipticCurvePrivateKey, endpoint: str, subject: str, now: float) -> str:
    parts = urlsplit(endpoint)
    header = {"typ": "JWT", "alg": "ES256"}
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(now) + _VAPID_LIFETIME_SECONDS,
              "sub": subject}
    signing_input = ".".join(
        b64url(json.dumps(x, separators=(",", ":")).encode()) for x in (header, claims))
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    return f"{signing_input}.{b64url(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def encrypt(payload: bytes, subscription: Subscription) -> bytes:
    """aes128gcm with a fresh ephemeral key per message (RFC 8291)."""
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    return http_ece.encrypt(
        payload,
        salt=os.urandom(16),
        private_key=ephemeral,
        dh=unb64url(subscription.p256dh),
        auth_secret=unb64url(subscription.auth),
        version="aes128gcm",
    )


class WebPushSender:
    def __init__(self, client: httpx.Client, private_key: str, subject: str) -> None:
        if not (subject.startswith("mailto:") or subject.startswith("https://")):
            raise ValueError("the VAPID subject must be a mailto: or https: URL")
        self._client = client
        self._key = vapid_private_key(private_key)
        self._public = vapid_public_key(self._key)
        self._subject = subject

    @property
    def public_key(self) -> str:
        return self._public

    def send(self, subscription: Subscription, notification: Notification) -> DeliveryResult:
        if not endpoint_allowed(subscription.endpoint):
            _log.warning("push.endpoint_refused subscription_id=%s", subscription.id)
            return DeliveryResult.GONE
        body = encrypt(json.dumps(notification.payload()).encode(), subscription)
        headers = {
            "Authorization": (f"vapid t={vapid_jwt(self._key, subscription.endpoint, self._subject, time.time())}, "
                              f"k={self._public}"),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(int(NOTIFICATION_TTL.total_seconds())),
            "Urgency": URGENCY[notification.category],
        }
        try:
            response = self._client.post(subscription.endpoint, content=body, headers=headers)
        except httpx.HTTPError as exc:
            _log.warning("push.unreachable error=%s", type(exc).__name__)
            return DeliveryResult.RETRY
        status = response.status_code
        if status in (200, 201, 202):
            return DeliveryResult.SENT
        if status in (404, 410):
            return DeliveryResult.GONE
        if status == 429 or status >= 500:
            return DeliveryResult.RETRY
        _log.warning("push.refused status=%s subscription_id=%s", status, subscription.id)
        return DeliveryResult.FAILED
