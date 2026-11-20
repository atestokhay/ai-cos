"""WebAuthn challenges.

A step-up challenge is derived from the action it authorises, so an assertion
made for one action cannot be presented for another: the subject names the
action and, for an approval, the request id and payload hash (api-spec §3.3,
business-rules §9.3). The nonce makes every challenge single-use.
"""

import hashlib
import json
import secrets
import uuid
from decimal import Decimal
from enum import StrEnum

CHALLENGE_TTL_SECONDS = 300


class ChallengePurpose(StrEnum):
    REGISTER = "register"
    LOGIN = "login"
    STEP_UP = "step_up"


def new_nonce() -> bytes:
    return secrets.token_bytes(32)


def derive_step_up_challenge(subject: str, nonce: bytes) -> bytes:
    return hashlib.sha256(b"aicos-step-up/v1\0" + subject.encode() + b"\0" + nonce).digest()


def approval_subject(approval_id: uuid.UUID, payload_hash: str) -> str:
    return f"approval:{approval_id}:{payload_hash}"


def budget_subject(scope: str, scope_id: str, cap: Decimal) -> str:
    canonical = json.dumps(
        {"scope": scope, "scope_id": scope_id, "cap": format(cap.normalize(), "f")},
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"budget:{hashlib.sha256(canonical.encode()).hexdigest()}"


def emergency_resume_subject() -> str:
    return "emergency:resume"


def passkey_add_subject() -> str:
    return "passkey:add"


def passkey_revoke_subject(passkey_id: uuid.UUID) -> str:
    return f"passkey:revoke:{passkey_id}"


def recovery_codes_subject() -> str:
    return "recovery_codes:regenerate"
