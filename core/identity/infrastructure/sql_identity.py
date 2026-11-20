"""Identity tables (migration 0039). Works with the `app` role, which the API
and the gateway (for step-up verification) both hold."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Engine, text

from core.foundation.ids import new_uuid7
from core.identity.domain.challenges import ChallengePurpose
from core.identity.domain.entities import Challenge, Founder, Passkey, Session, SessionScope


def _uuid(value: object) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _passkey(row) -> Passkey:
    return Passkey(
        id=_uuid(row.id),
        credential_id=bytes(row.credential_id),
        public_key=bytes(row.public_key),
        sign_count=row.sign_count,
        label=row.label,
        created_at=_aware(row.created_at),
        last_used_at=_aware(row.last_used_at),
        revoked_at=_aware(row.revoked_at),
    )


def _session(row) -> Session:
    return Session(
        id=_uuid(row.id),
        scope=SessionScope(row.scope),
        created_at=_aware(row.created_at),
        expires_at=_aware(row.expires_at),
        verified_at=_aware(row.verified_at),
        revoked_at=_aware(row.revoked_at),
    )


_PASSKEY_COLUMNS = (
    "id, credential_id, public_key, sign_count, label, created_at, last_used_at, revoked_at"
)
_SESSION_COLUMNS = "id, scope, created_at, expires_at, verified_at, revoked_at"


class SqlIdentityStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # founder ---------------------------------------------------------------
    def get_founder(self) -> Founder | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT display_name, user_handle FROM founder WHERE id = 1")
            ).one_or_none()
        return None if row is None else Founder(row.display_name, bytes(row.user_handle))

    def create_founder(self, founder: Founder) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "INSERT INTO founder (id, display_name, user_handle) "
                    "VALUES (1, :name, :handle) ON CONFLICT (id) DO NOTHING"
                ),
                {"name": founder.display_name, "handle": founder.user_handle},
            )
        return result.rowcount == 1

    # passkeys --------------------------------------------------------------
    def active_passkeys(self) -> list[Passkey]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    f"SELECT {_PASSKEY_COLUMNS} FROM passkey "
                    "WHERE revoked_at IS NULL ORDER BY created_at"
                )
            ).all()
        return [_passkey(r) for r in rows]

    def get_passkey_by_credential(self, credential_id: bytes) -> Passkey | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(f"SELECT {_PASSKEY_COLUMNS} FROM passkey WHERE credential_id = :cid"),
                {"cid": credential_id},
            ).one_or_none()
        return None if row is None else _passkey(row)

    def add_passkey(self, passkey: Passkey) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO passkey (id, credential_id, public_key, sign_count, label) "
                    "VALUES (:id, :cid, :pk, :sc, :label)"
                ),
                {
                    "id": str(passkey.id),
                    "cid": passkey.credential_id,
                    "pk": passkey.public_key,
                    "sc": passkey.sign_count,
                    "label": passkey.label,
                },
            )

    def record_passkey_use(self, passkey_id: uuid.UUID, sign_count: int, now: datetime) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE passkey SET sign_count = :sc, last_used_at = :now WHERE id = :id"
                ),
                {"id": str(passkey_id), "sc": sign_count, "now": now},
            )

    def revoke_passkey(self, passkey_id: uuid.UUID, now: datetime) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "UPDATE passkey SET revoked_at = :now "
                    "WHERE id = :id AND revoked_at IS NULL"
                ),
                {"id": str(passkey_id), "now": now},
            )
        return result.rowcount == 1

    # sessions --------------------------------------------------------------
    def create_session(
        self, session_id: uuid.UUID, token_hash: str, scope: SessionScope,
        now: datetime, expires_at: datetime,
    ) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO session (id, token_hash, scope, created_at, expires_at, verified_at) "
                    "VALUES (:id, :th, :scope, :now, :exp, :now)"
                ),
                {"id": str(session_id), "th": token_hash, "scope": scope.value,
                 "now": now, "exp": expires_at},
            )

    def get_session(self, token_hash: str) -> Session | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(f"SELECT {_SESSION_COLUMNS} FROM session WHERE token_hash = :th"),
                {"th": token_hash},
            ).one_or_none()
        return None if row is None else _session(row)

    def list_sessions(self, now: datetime) -> list[Session]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    f"SELECT {_SESSION_COLUMNS} FROM session "
                    "WHERE revoked_at IS NULL AND expires_at > :now ORDER BY created_at DESC"
                ),
                {"now": now},
            ).all()
        return [_session(r) for r in rows]

    def revoke_session(self, session_id: uuid.UUID, now: datetime) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "UPDATE session SET revoked_at = :now "
                    "WHERE id = :id AND revoked_at IS NULL"
                ),
                {"id": str(session_id), "now": now},
            )
        return result.rowcount == 1

    # challenges ------------------------------------------------------------
    def create_challenge(self, challenge: Challenge) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO webauthn_challenge (id, purpose, challenge, subject, expires_at) "
                    "VALUES (:id, :purpose, :challenge, :subject, :exp)"
                ),
                {
                    "id": str(challenge.id),
                    "purpose": challenge.purpose.value,
                    "challenge": challenge.challenge,
                    "subject": challenge.subject,
                    "exp": challenge.expires_at,
                },
            )

    def consume_challenge(
        self, challenge_id: uuid.UUID, purpose: ChallengePurpose, now: datetime
    ) -> Challenge | None:
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    "UPDATE webauthn_challenge SET used_at = :now "
                    "WHERE id = :id AND purpose = :purpose AND used_at IS NULL "
                    "AND expires_at > :now "
                    "RETURNING id, purpose, challenge, subject, expires_at, used_at"
                ),
                {"id": str(challenge_id), "purpose": purpose.value, "now": now},
            ).one_or_none()
        if row is None:
            return None
        return Challenge(
            id=_uuid(row.id),
            purpose=ChallengePurpose(row.purpose),
            challenge=bytes(row.challenge),
            expires_at=_aware(row.expires_at),
            subject=row.subject,
            used_at=_aware(row.used_at),
        )

    # recovery codes --------------------------------------------------------
    def replace_recovery_codes(self, code_hashes: list[str], now: datetime) -> None:
        with self._engine.begin() as conn:
            # Old unused codes stop working; used ones stay as history.
            conn.execute(
                text("UPDATE recovery_code SET used_at = :now WHERE used_at IS NULL"),
                {"now": now},
            )
            for code_hash in code_hashes:
                conn.execute(
                    text("INSERT INTO recovery_code (id, code_hash) VALUES (:id, :h)"),
                    {"id": str(new_uuid7()), "h": code_hash},
                )

    def consume_recovery_code(self, code_hash: str, now: datetime) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "UPDATE recovery_code SET used_at = :now "
                    "WHERE code_hash = :h AND used_at IS NULL"
                ),
                {"h": code_hash, "now": now},
            )
        return result.rowcount == 1

    def unused_recovery_code_count(self) -> int:
        with self._engine.connect() as conn:
            return conn.execute(
                text("SELECT count(*) FROM recovery_code WHERE used_at IS NULL")
            ).scalar_one()
