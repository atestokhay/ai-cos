"""Push notifications in the gateway: the only process holding the VAPID
private key. Adapters turn governance events into notifications at the moment
they happen; a background loop delivers the outbox and watches health."""

import logging
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from core.contracts.governance import BudgetScope
from core.governance.domain.entities import ApprovalRequest
from core.notifications.application.ports import PushSenderPort, SubscriptionStorePort
from core.notifications.application.use_cases import Notify, deliver
from core.notifications.domain.notifications import (
    Category,
    Notification,
    approval_requested,
    budget_threshold,
)

_log = logging.getLogger(__name__)


class ApprovalNotifier:
    """ApprovalNotifierPort: the moment an ApprovalRequest is stored."""

    def __init__(self, notify: Notify) -> None:
        self._notify = notify

    def approval_requested(self, request: ApprovalRequest) -> None:
        self._notify(approval_requested(request.id, request.tool))


class NotifyingBudgetAlerts:
    """BudgetAlertPort: CheckBudget calls it once per scope and period when a
    threshold of 80% or more is crossed (its audit event is written first)."""

    def __init__(self, logging_alerts, notify: Notify) -> None:
        self._logging = logging_alerts
        self._notify = notify

    def notify_founder(self, scope: BudgetScope, scope_id: str, threshold: int, subject: str) -> None:
        self._logging.notify_founder(scope, scope_id, threshold, subject)
        self._notify(budget_threshold(scope.value, scope_id, threshold, subject))


@dataclass
class PushServices:
    subscriptions: SubscriptionStorePort
    sender: PushSenderPort | None
    public_key: str | None

    def send_test(self) -> int:
        """A test notification to every active subscription, now."""
        if self.sender is None:
            return 0
        seen: dict[uuid.UUID, object] = {}
        for category in Category:
            for subscription in self.subscriptions.active_for(category):
                seen.setdefault(subscription.id, subscription)
        notification = Notification(
            category=Category.HEALTH, title="AI-COS test notification",
            body="Notifications reach this device.", url="#/settings",
            dedupe_key=f"test:{uuid.uuid4()}",
        )
        sent = 0
        for subscription in seen.values():
            delivered, _ = deliver(self.sender, self.subscriptions, [subscription], notification)
            sent += int(delivered)
        return sent


class BackgroundLoop:
    """Runs the given steps every `interval` seconds on a daemon thread. One
    failing step is logged and does not stop the others."""

    def __init__(self, steps: Sequence[Callable[[], object]], interval: float = 5.0) -> None:
        self._steps = tuple(steps)
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> None:
        for step in self._steps:
            try:
                step()
            except Exception:
                _log.exception("gateway.background_step_failed")

    def start(self) -> None:
        if self._thread is None and self._steps:
            self._thread = threading.Thread(target=self._run, name="gateway-background", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self.run_once()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 1)
