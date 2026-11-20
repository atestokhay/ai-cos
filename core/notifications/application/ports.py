import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from core.notifications.domain.notifications import Category, Notification


@dataclass(frozen=True)
class Subscription:
    id: uuid.UUID
    endpoint: str
    p256dh: str
    auth: str
    categories: frozenset[Category]


class DeliveryResult(StrEnum):
    SENT = "sent"
    GONE = "gone"  # the browser unsubscribed: revoke
    RETRY = "retry"  # rate limited or the push service is down
    FAILED = "failed"  # refused; counts towards revocation


class NotificationOutboxPort(Protocol):
    def add(self, notification: Notification) -> bool:
        """False if a notification with the same dedupe key exists."""
        ...

    def pending(self, limit: int) -> list[tuple[Notification, float]]:
        """Pending notifications with their age in seconds, oldest first."""
        ...

    def finish(self, notification_id: uuid.UUID, status: str) -> None: ...
    def attempted(self, notification_id: uuid.UUID) -> None: ...


class SubscriptionStorePort(Protocol):
    def active_for(self, category: Category) -> list[Subscription]: ...
    def mark_success(self, subscription_id: uuid.UUID) -> None: ...
    def mark_failure(self, subscription_id: uuid.UUID, revoke_after: int) -> None: ...
    def revoke(self, subscription_id: uuid.UUID) -> None: ...


class PushSenderPort(Protocol):
    def send(self, subscription: Subscription, notification: Notification) -> DeliveryResult: ...
