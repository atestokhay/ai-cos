"""Outbox and subscriptions (migration 0043). The gateway and API use the app
role; the worker can only add notifications."""

import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import Engine, text

from core.foundation.ids import new_uuid7
from core.notifications.application.ports import Subscription
from core.notifications.domain.notifications import Category, Notification


class SqlNotificationOutbox:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def add(self, notification: Notification) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "INSERT INTO notification (id, category, title, body, url, dedupe_key) "
                    "VALUES (:id, :c, :t, :b, :u, :k) ON CONFLICT (dedupe_key) DO NOTHING"
                ),
                {"id": str(new_uuid7()), "c": notification.category.value, "t": notification.title,
                 "b": notification.body, "u": notification.url, "k": notification.dedupe_key},
            )
        return result.rowcount == 1

    def pending(self, limit: int) -> list[tuple[Notification, float]]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, category, title, body, url, dedupe_key, attempts, "
                    "EXTRACT(EPOCH FROM now() - created_at) AS age FROM notification "
                    "WHERE status = 'pending' ORDER BY created_at LIMIT :n"
                ),
                {"n": limit},
            ).all()
        return [
            (Notification(id=uuid.UUID(str(r.id)), category=Category(r.category), title=r.title,
                          body=r.body, url=r.url, dedupe_key=r.dedupe_key, attempts=r.attempts),
             float(r.age))
            for r in rows
        ]

    def finish(self, notification_id: uuid.UUID, status: str) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE notification SET status = :s, attempts = attempts + 1, "
                     "sent_at = CASE WHEN :s = 'sent' THEN now() ELSE sent_at END "
                     "WHERE id = :id AND status = 'pending'"),
                {"id": str(notification_id), "s": status},
            )

    def attempted(self, notification_id: uuid.UUID) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("UPDATE notification SET attempts = attempts + 1 WHERE id = :id"),
                         {"id": str(notification_id)})


def _subscription(row) -> Subscription:
    return Subscription(id=uuid.UUID(str(row.id)), endpoint=row.endpoint, p256dh=row.p256dh,
                        auth=row.auth, categories=frozenset(Category(c) for c in row.categories))


class SqlSubscriptionStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def active_for(self, category: Category) -> list[Subscription]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, endpoint, p256dh, auth, categories FROM push_subscription "
                     "WHERE revoked_at IS NULL AND :c = ANY(categories) ORDER BY created_at"),
                {"c": category.value},
            ).all()
        return [_subscription(r) for r in rows]

    def mark_success(self, subscription_id: uuid.UUID) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("UPDATE push_subscription SET last_success_at = now(), "
                              "failure_count = 0 WHERE id = :id"), {"id": str(subscription_id)})

    def mark_failure(self, subscription_id: uuid.UUID, revoke_after: int) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE push_subscription SET failure_count = failure_count + 1, "
                     "revoked_at = CASE WHEN failure_count + 1 >= :n THEN now() ELSE revoked_at END "
                     "WHERE id = :id"),
                {"id": str(subscription_id), "n": revoke_after},
            )

    def revoke(self, subscription_id: uuid.UUID) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("UPDATE push_subscription SET revoked_at = now() "
                              "WHERE id = :id AND revoked_at IS NULL"), {"id": str(subscription_id)})

    # -- the founder's management, through the API -------------------------
    def upsert(self, endpoint: str, p256dh: str, auth: str, label: str,
               categories: list[str]) -> uuid.UUID:
        """A browser re-subscribing with the same endpoint replaces its keys."""
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    "INSERT INTO push_subscription (id, endpoint, p256dh, auth, label, categories) "
                    "VALUES (:id, :e, :p, :a, :l, :c) ON CONFLICT (endpoint) DO UPDATE SET "
                    "p256dh = EXCLUDED.p256dh, auth = EXCLUDED.auth, label = EXCLUDED.label, "
                    "categories = EXCLUDED.categories, revoked_at = NULL, failure_count = 0 "
                    "RETURNING id"
                ),
                {"id": str(new_uuid7()), "e": endpoint, "p": p256dh, "a": auth, "l": label,
                 "c": categories},
            ).one()
        return uuid.UUID(str(row.id))

    def set_categories(self, subscription_id: uuid.UUID, categories: list[str]) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text("UPDATE push_subscription SET categories = :c "
                     "WHERE id = :id AND revoked_at IS NULL"),
                {"id": str(subscription_id), "c": categories},
            )
        return result.rowcount == 1

    def list(self) -> list[dict]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, endpoint, label, categories, created_at, last_success_at, "
                     "failure_count FROM push_subscription WHERE revoked_at IS NULL "
                     "ORDER BY created_at")
            ).all()
        out = []
        for r in rows:
            created = r.created_at.astimezone(timezone.utc).isoformat() if r.created_at else None
            last = r.last_success_at.astimezone(timezone.utc).isoformat() if r.last_success_at else None
            # The endpoint is a capability URL: show only its push service.
            service = r.endpoint.split("/")[2] if "//" in r.endpoint else ""
            out.append({"id": str(r.id), "label": r.label, "service": service,
                        "categories": list(r.categories), "created_at": created,
                        "last_success_at": last, "failure_count": r.failure_count})
        return out


__all__ = ["SqlNotificationOutbox", "SqlSubscriptionStore", "datetime", "json"]
