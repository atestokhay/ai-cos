"""Founder authentication: passkey registration and login, sessions, step-up
verification, recovery codes and the console setup code."""

import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from core.foundation.ids import new_uuid7
from core.identity.application.ports import IdentityStorePort, WebAuthnPort
from core.identity.domain.challenges import (
    CHALLENGE_TTL_SECONDS,
    ChallengePurpose,
    derive_step_up_challenge,
    new_nonce,
)
from core.identity.domain.entities import Challenge, Founder, Passkey, Session, SessionScope
from core.identity.domain.exceptions import (
    AuthenticationFailedError,
    FounderNotEnrolledError,
    PasskeyPolicyError,
)
from core.identity.domain.policy import RECOVERY_SESSION_TTL, SESSION_TTL
from core.identity.domain.tokens import (
    RECOVERY_CODE_COUNT,
    hash_token,
    new_recovery_code,
    new_token,
    normalize_recovery_code,
)

_log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Sessions:
    def __init__(self, store: IdentityStorePort) -> None:
        self._store = store

    def open(self, scope: SessionScope) -> str:
        """Create a session and return its token. Only the hash is stored."""
        now = _now()
        token = new_token()
        ttl = SESSION_TTL if scope is SessionScope.FULL else RECOVERY_SESSION_TTL
        self._store.create_session(new_uuid7(), hash_token(token), scope, now, now + ttl)
        return token

    def authenticate(self, token: str | None) -> Session | None:
        """The live session for this token, or None."""
        if not token:
            return None
        session = self._store.get_session(hash_token(token))
        if session is None or session.revoked_at is not None:
            return None
        if session.expires_at <= _now():
            return None
        return session

    def revoke(self, session_id: uuid.UUID) -> bool:
        return self._store.revoke_session(session_id, _now())

    def list_active(self) -> list[Session]:
        return self._store.list_sessions(_now())


class Ceremonies:
    """Registration, login and step-up. Every challenge is single-use and expires."""

    def __init__(self, store: IdentityStorePort, webauthn: WebAuthnPort) -> None:
        self._store = store
        self._webauthn = webauthn

    # -- registration -------------------------------------------------------
    def begin_registration(self) -> tuple[uuid.UUID, dict[str, Any]]:
        founder = self._store.get_founder()
        if founder is None:
            raise FounderNotEnrolledError("no founder is enrolled; issue a setup code first")
        challenge = self._new_challenge(ChallengePurpose.REGISTER, secrets.token_bytes(32))
        exclude = [p.credential_id for p in self._store.active_passkeys()]
        return challenge.id, self._webauthn.registration_options(
            founder, challenge.challenge, exclude
        )

    def finish_registration(
        self, challenge_id: uuid.UUID, credential: dict[str, Any], label: str
    ) -> Passkey:
        challenge = self._consume(challenge_id, ChallengePurpose.REGISTER)
        credential_id, public_key, sign_count = self._webauthn.verify_registration(
            credential, challenge.challenge
        )
        if self._store.get_passkey_by_credential(credential_id) is not None:
            raise AuthenticationFailedError("this passkey is already registered")
        passkey = Passkey(
            id=new_uuid7(),
            credential_id=credential_id,
            public_key=public_key,
            sign_count=sign_count,
            label=(label or "passkey").strip()[:80],
            created_at=_now(),
        )
        self._store.add_passkey(passkey)
        _log.info("identity.passkey_registered passkey_id=%s", passkey.id)
        return passkey

    # -- login --------------------------------------------------------------
    def begin_login(self) -> tuple[uuid.UUID, dict[str, Any]]:
        challenge = self._new_challenge(ChallengePurpose.LOGIN, secrets.token_bytes(32))
        allow = [p.credential_id for p in self._store.active_passkeys()]
        return challenge.id, self._webauthn.authentication_options(challenge.challenge, allow)

    def finish_login(self, challenge_id: uuid.UUID, credential: dict[str, Any]) -> Passkey:
        challenge = self._consume(challenge_id, ChallengePurpose.LOGIN)
        return self._verify_assertion(credential, challenge.challenge)

    # -- step-up ------------------------------------------------------------
    def begin_step_up(self, subject: str) -> tuple[uuid.UUID, dict[str, Any]]:
        challenge_bytes = derive_step_up_challenge(subject, new_nonce())
        challenge = self._new_challenge(ChallengePurpose.STEP_UP, challenge_bytes, subject)
        allow = [p.credential_id for p in self._store.active_passkeys()]
        return challenge.id, self._webauthn.authentication_options(challenge.challenge, allow)

    def verify_step_up(
        self, challenge_id: uuid.UUID, subject: str, credential: dict[str, Any]
    ) -> Passkey:
        """Accept only a fresh assertion made for exactly this subject.

        The subject is recomputed by the caller from the action it is about to
        perform; a challenge issued for any other action does not match.
        """
        challenge = self._consume(challenge_id, ChallengePurpose.STEP_UP)
        if challenge.subject != subject:
            raise AuthenticationFailedError("the passkey assertion was made for a different action")
        return self._verify_assertion(credential, challenge.challenge)

    # -- internals ----------------------------------------------------------
    def _new_challenge(
        self, purpose: ChallengePurpose, value: bytes, subject: str | None = None
    ) -> Challenge:
        challenge = Challenge(
            id=new_uuid7(),
            purpose=purpose,
            challenge=value,
            expires_at=_now() + timedelta(seconds=CHALLENGE_TTL_SECONDS),
            subject=subject,
        )
        self._store.create_challenge(challenge)
        return challenge

    def _consume(self, challenge_id: uuid.UUID, purpose: ChallengePurpose) -> Challenge:
        challenge = self._store.consume_challenge(challenge_id, purpose, _now())
        if challenge is None:
            raise AuthenticationFailedError("the challenge is unknown, expired or already used")
        return challenge

    def _verify_assertion(self, credential: dict[str, Any], challenge: bytes) -> Passkey:
        credential_id = self._webauthn.credential_id_of(credential)
        passkey = self._store.get_passkey_by_credential(credential_id)
        if passkey is None or passkey.revoked_at is not None:
            raise AuthenticationFailedError("unknown or revoked passkey")
        sign_count = self._webauthn.verify_authentication(credential, challenge, passkey)
        self._store.record_passkey_use(passkey.id, sign_count, _now())
        return passkey


class Passkeys:
    def __init__(self, store: IdentityStorePort) -> None:
        self._store = store

    def list(self) -> list[Passkey]:
        return self._store.active_passkeys()

    def revoke(self, passkey_id: uuid.UUID) -> None:
        active = self._store.active_passkeys()
        if not any(p.id == passkey_id for p in active):
            raise PasskeyPolicyError("no such active passkey")
        if len(active) <= 1:
            raise PasskeyPolicyError("the last passkey cannot be revoked")
        self._store.revoke_passkey(passkey_id, _now())
        _log.info("identity.passkey_revoked passkey_id=%s", passkey_id)


class Recovery:
    """Offline recovery codes and the console setup code (break-glass)."""

    def __init__(self, store: IdentityStorePort, sessions: Sessions) -> None:
        self._store = store
        self._sessions = sessions

    def regenerate_codes(self) -> list[str]:
        """Replace every recovery code. The plain codes are shown once."""
        codes = [new_recovery_code() for _ in range(RECOVERY_CODE_COUNT)]
        self._store.replace_recovery_codes([hash_token(c) for c in codes], _now())
        return codes

    def redeem_code(self, code: str) -> str:
        """Exchange one recovery code for a recovery-scope session token."""
        if not self._store.consume_recovery_code(
            hash_token(normalize_recovery_code(code)), _now()
        ):
            raise AuthenticationFailedError("invalid or used recovery code")
        _log.warning("identity.recovery_code_redeemed")
        return self._sessions.open(SessionScope.RECOVERY)

    def redeem_setup_token(self, token: str) -> Session:
        session = self._sessions.authenticate(token)
        if session is None or session.scope is not SessionScope.RECOVERY:
            raise AuthenticationFailedError("invalid or expired setup code")
        return session

    def unused_codes(self) -> int:
        return self._store.unused_recovery_code_count()

    def issue_setup_token(self, display_name: str) -> str:
        """Server console only: enrol the founder if needed and open a
        recovery-scope session for registering a passkey."""
        if self._store.get_founder() is None:
            self._store.create_founder(
                Founder(display_name=display_name, user_handle=secrets.token_bytes(32))
            )
        return self._sessions.open(SessionScope.RECOVERY)
