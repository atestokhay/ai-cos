"""Producing and delivering notifications."""

import logging
from collections.abc import Callable
from datetime import datetime, timezone

from core.notifications.application.ports import (
    DeliveryResult,
    NotificationOutboxPort,
    PushSenderPort,
    Subscription,
    SubscriptionStorePort,
)
from core.notifications.domain.notifications import (
    MAX_ATTEMPTS,
    MAX_SUBSCRIPTION_FAILURES,
    NOTIFICATION_TTL,
    Category,
    Notification,
    health_changed,
)

_log = logging.getLogger(__name__)


class Notify:
    """Record a notification at the moment its event happens. Never raises:
    a notification must not undo or block the action it reports."""

    def __init__(self, outbox: NotificationOutboxPort) -> None:
        self._outbox = outbox

    def __call__(self, notification: Notification) -> bool:
        try:
            return self._outbox.add(notification)
        except Exception:
            _log.exception("notifications.record_failed key=%s", notification.dedupe_key)
            return False


def deliver(
    sender: PushSenderPort,
    subscriptions: SubscriptionStorePort | None,
    targets: list[Subscription],
    notification: Notification,
) -> tuple[bool, bool]:
    """Send to each target. Returns (delivered to any, worth retrying)."""
    delivered = retry = False
    for subscription in targets:
        result = sender.send(subscription, notification)
        if result is DeliveryResult.SENT:
            delivered = True
            if subscriptions is not None:
                subscriptions.mark_success(subscription.id)
        elif result is DeliveryResult.GONE:
            if subscriptions is not None:
                subscriptions.revoke(subscription.id)
        elif result is DeliveryResult.RETRY:
            retry = True
        elif subscriptions is not None:
            subscriptions.mark_failure(subscription.id, MAX_SUBSCRIPTION_FAILURES)
    return delivered, retry


class DispatchNotifications:
    """Gateway step: send pending notifications. Without a sender (no VAPID
    keys configured) it only expires stale rows."""

    def __init__(
        self,
        outbox: NotificationOutboxPort,
        subscriptions: SubscriptionStorePort,
        sender: PushSenderPort | None,
    ) -> None:
        self._outbox = outbox
        self._subscriptions = subscriptions
        self._sender = sender

    def execute(self) -> int:
        handled = 0
        for notification, age in self._outbox.pending(50):
            if age > NOTIFICATION_TTL.total_seconds():
                self._outbox.finish(notification.id, "expired")
                handled += 1
                continue
            if self._sender is None:
                continue
            targets = self._subscriptions.active_for(notification.category)
            if not targets:
                self._outbox.finish(notification.id, "no_subscribers")
                handled += 1
                continue
            delivered, retry = deliver(self._sender, self._subscriptions, targets, notification)
            if retry and not delivered and notification.attempts + 1 < MAX_ATTEMPTS:
                self._outbox.attempted(notification.id)
                continue
            self._outbox.finish(notification.id, "sent" if delivered else "expired")
            handled += 1
        return handled


class HealthWatch:
    """Health alerts from the Phase 1 readiness check. Sent directly, not via
    the outbox: the alert has to go out when the database itself is down, so
    the last known subscriptions are kept in memory."""

    COMPONENT = "The database"

    def __init__(
        self,
        check: Callable[[], object],
        subscriptions: SubscriptionStorePort,
        sender: PushSenderPort | None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._check = check
        self._subscriptions = subscriptions
        self._sender = sender
        self._clock = clock
        self._last_ok: bool | None = None
        self._known: list[Subscription] = []

    def execute(self) -> int:
        status = self._check()
        ok = getattr(status, "value", status) == "ok"
        if ok:
            try:
                self._known = self._subscriptions.active_for(Category.HEALTH)
            except Exception:
                _log.exception("notifications.health_subscriptions_unavailable")
        changed = self._last_ok is not None and ok != self._last_ok
        self._last_ok = ok
        if not changed or self._sender is None or not self._known:
            return 0
        notification = health_changed(self.COMPONENT, ok, self._clock().isoformat(timespec="seconds"))
        _log.warning("notifications.health_changed healthy=%s", ok)
        # While the database is down, delivery results cannot be recorded.
        delivered, _ = deliver(self._sender, self._subscriptions if ok else None,
                               self._known, notification)
        return int(delivered)
