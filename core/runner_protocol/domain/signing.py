"""What the gateway signs and the Runner checks. Pure.

The signed string binds the method, path, a timestamp, a single-use nonce and
the SHA-256 of the exact body bytes, so a captured request cannot be replayed,
redirected to another endpoint or altered.
"""

import hashlib
import re
from collections import OrderedDict
from collections.abc import Callable

PROTOCOL = "aicos-runner/v1"
# Clock skew tolerated between the two hosts; also how long nonces are kept.
MAX_SKEW_SECONDS = 60

HEADER_KEY_ID = "X-AICOS-Key-Id"
HEADER_TIMESTAMP = "X-AICOS-Timestamp"
HEADER_NONCE = "X-AICOS-Nonce"
HEADER_SIGNATURE = "X-AICOS-Signature"

_NONCE = re.compile(r"^[A-Za-z0-9_-]{22,64}$")


class SignatureRejected(Exception):
    """Why a request is refused. Never says which check passed."""


def body_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def canonical_string(method: str, path: str, timestamp: int, nonce: str, body: bytes) -> bytes:
    return "\n".join([PROTOCOL, method.upper(), path, str(timestamp), nonce, body_digest(body)]).encode()


class ReplayGuard:
    """Rejects stale or future timestamps and any nonce seen within the window."""

    def __init__(self, clock: Callable[[], float], window: int = MAX_SKEW_SECONDS,
                 capacity: int = 100_000) -> None:
        self._clock = clock
        self._window = window
        self._capacity = capacity
        self._seen: OrderedDict[str, float] = OrderedDict()

    def check(self, timestamp: int, nonce: str) -> None:
        now = self._clock()
        if not _NONCE.match(nonce or ""):
            raise SignatureRejected("malformed nonce")
        if abs(now - timestamp) > self._window:
            raise SignatureRejected("timestamp outside the accepted window")
        while self._seen and next(iter(self._seen.values())) < now - 2 * self._window:
            self._seen.popitem(last=False)
        if nonce in self._seen:
            raise SignatureRejected("nonce already used")
        if len(self._seen) >= self._capacity:
            # Refuse rather than forget nonces that could still be replayed.
            raise SignatureRejected("too many requests in the replay window")
        self._seen[nonce] = now
