"""Web Push: the founder's push subscriptions and a notification outbox
(architecture §8, api-spec §4).

- push_subscription: one row per browser/device. The API (app role) creates
  and revokes them; the gateway (also app role) reads them and records
  delivery failures. Only the endpoint and the browser's public keys are
  stored; the VAPID private key lives in the gateway's environment.
- notification: what to tell the founder, written at the moment it happens
  by the gateway (approvals, budget thresholds) or the worker (blocked and
  accepted tasks), and sent by the gateway. dedupe_key makes a repeated write
  a no-op. Health alerts do not go through this table: they must still be
  sent when the database is the thing that is down.

Revision ID: 0043
Revises: 0042
"""

from alembic import op

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | None = None
depends_on: str | None = None

_CATEGORIES = "'approval','blocked','budget','health','completion'"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE push_subscription (
            id              UUID PRIMARY KEY,
            endpoint        TEXT NOT NULL,
            p256dh          TEXT NOT NULL,
            auth            TEXT NOT NULL,
            label           TEXT NOT NULL DEFAULT '',
            categories      TEXT[] NOT NULL DEFAULT ARRAY[{_CATEGORIES}],
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_success_at TIMESTAMPTZ,
            failure_count   INTEGER NOT NULL DEFAULT 0,
            revoked_at      TIMESTAMPTZ,
            CONSTRAINT uq_push_subscription_endpoint UNIQUE (endpoint),
            CONSTRAINT ck_push_subscription_categories
                CHECK (categories <@ ARRAY[{_CATEGORIES}])
        )
    """)
    op.execute(f"""
        CREATE TABLE notification (
            id          UUID PRIMARY KEY,
            category    TEXT NOT NULL CHECK (category IN ({_CATEGORIES})),
            title       TEXT NOT NULL,
            body        TEXT NOT NULL,
            url         TEXT NOT NULL,
            dedupe_key  TEXT NOT NULL,
            status      TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending','sent','no_subscribers','expired')),
            attempts    INTEGER NOT NULL DEFAULT 0,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            sent_at     TIMESTAMPTZ,
            CONSTRAINT uq_notification_dedupe UNIQUE (dedupe_key)
        )
    """)
    op.execute("CREATE INDEX idx_notification_pending ON notification (created_at) "
               "WHERE status = 'pending'")
    op.execute("GRANT INSERT, SELECT, UPDATE ON push_subscription TO app")
    op.execute("GRANT INSERT, SELECT, UPDATE ON notification TO app")
    op.execute("GRANT INSERT ON notification TO worker")
    # ON CONFLICT (dedupe_key) needs to read the conflict column, nothing else.
    op.execute("GRANT SELECT (dedupe_key) ON notification TO worker")


def downgrade() -> None:
    op.execute("DROP TABLE notification")
    op.execute("DROP TABLE push_subscription")
