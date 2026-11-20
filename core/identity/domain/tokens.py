"""Opaque tokens and their stored form. Only hashes are ever stored."""

import base64
import hashlib
import hmac
import secrets

# Recovery codes: 3 groups of 4 base32 characters (60 bits each).
RECOVERY_CODE_COUNT = 10


def new_token() -> str:
    """A session or setup token: 256 random bits, URL-safe."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_token_for(session_token: str) -> str:
    """Bound to the session: only a holder of the (HttpOnly) session cookie can
    derive it, and the browser receives it only from an authenticated response."""
    return hashlib.sha256(b"aicos-csrf/v1\0" + session_token.encode()).hexdigest()


def csrf_matches(session_token: str, presented: str | None) -> bool:
    return presented is not None and hmac.compare_digest(csrf_token_for(session_token), presented)


def new_recovery_code() -> str:
    raw = base64.b32encode(secrets.token_bytes(8)).decode().rstrip("=")[:12]
    return f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"


def normalize_recovery_code(code: str) -> str:
    cleaned = "".join(ch for ch in code.upper() if ch.isalnum())
    return f"{cleaned[0:4]}-{cleaned[4:8]}-{cleaned[8:12]}" if len(cleaned) == 12 else cleaned
