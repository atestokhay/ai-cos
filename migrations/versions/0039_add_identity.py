"""Add founder identity tables (data-model §6).

A single founder. Passkeys store only the credential id and public key.
Sessions and recovery codes store hashes, never the token or code. The app
role (API) owns these tables; the gateway reads passkey to verify the
assertion that approves an action.

Revision ID: 0039
Revises: 0038
"""

from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE founder (
            id           INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            display_name TEXT NOT NULL,
            user_handle  BYTEA NOT NULL,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE passkey (
            id            UUID PRIMARY KEY,
            credential_id BYTEA NOT NULL,
            public_key    BYTEA NOT NULL,
            sign_count    BIGINT NOT NULL DEFAULT 0,
            label         TEXT NOT NULL,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_used_at  TIMESTAMPTZ,
            revoked_at    TIMESTAMPTZ,
            CONSTRAINT uq_passkey_credential UNIQUE (credential_id)
        )
    """)
    op.execute("""
        CREATE TABLE session (
            id          UUID PRIMARY KEY,
            token_hash  TEXT NOT NULL,
            scope       TEXT NOT NULL CHECK (scope IN ('full','recovery')),
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at  TIMESTAMPTZ NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL,
            revoked_at  TIMESTAMPTZ,
            CONSTRAINT uq_session_token UNIQUE (token_hash)
        )
    """)
    op.execute("""
        CREATE TABLE recovery_code (
            id        UUID PRIMARY KEY,
            code_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            used_at   TIMESTAMPTZ,
            CONSTRAINT uq_recovery_code UNIQUE (code_hash)
        )
    """)
    op.execute("""
        CREATE TABLE webauthn_challenge (
            id         UUID PRIMARY KEY,
            purpose    TEXT NOT NULL CHECK (purpose IN ('register','login','step_up')),
            challenge  BYTEA NOT NULL,
            -- What a step-up authorises, e.g. approval:<id>:<payload hash>.
            subject    TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at TIMESTAMPTZ NOT NULL,
            used_at    TIMESTAMPTZ
        )
    """)
    for table in ("founder", "passkey", "session", "recovery_code", "webauthn_challenge"):
        op.execute(f"GRANT INSERT, SELECT, UPDATE ON {table} TO app")


def downgrade() -> None:
    for table in ("webauthn_challenge", "recovery_code", "session", "passkey", "founder"):
        op.execute(f"DROP TABLE {table}")
