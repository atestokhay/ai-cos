import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from core.identity.domain.challenges import ChallengePurpose


class SessionScope(StrEnum):
    # Every founder capability.
    FULL = "full"
    # Setup or break-glass recovery: may only register and revoke passkeys.
    RECOVERY = "recovery"


@dataclass(frozen=True)
class Founder:
    display_name: str
    user_handle: bytes


@dataclass(frozen=True)
class Passkey:
    id: uuid.UUID
    credential_id: bytes
    public_key: bytes
    sign_count: int
    label: str
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class Session:
    id: uuid.UUID
    scope: SessionScope
    created_at: datetime
    expires_at: datetime
    verified_at: datetime
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class Challenge:
    id: uuid.UUID
    purpose: ChallengePurpose
    challenge: bytes
    expires_at: datetime
    subject: str | None = None
    used_at: datetime | None = None
