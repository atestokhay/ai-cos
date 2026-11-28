"""What the founder is told by push (architecture §8): five categories, short
messages with an in-app link, and no project content in the payload."""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from urllib.parse import urlsplit

# A notification nobody could receive within a day is stale.
NOTIFICATION_TTL = timedelta(hours=24)
# Delivery attempts per notification before it is given up.
MAX_ATTEMPTS = 5
# Consecutive failures before a subscription is revoked.
MAX_SUBSCRIPTION_FAILURES = 5


class Category(StrEnum):
    APPROVAL = "approval"
    BLOCKED = "blocked"  # blocked escalation
    BUDGET = "budget"  # budget threshold
    HEALTH = "health"  # health alert
    COMPLETION = "completion"


# Urgency (RFC 8030 §5.3): what interrupts the founder and what can wait.
URGENCY = {
    Category.APPROVAL: "high",
    Category.BLOCKED: "normal",
    Category.BUDGET: "high",
    Category.HEALTH: "high",
    Category.COMPLETION: "normal",
}


@dataclass(frozen=True)
class Notification:
    category: Category
    title: str
    body: str
    url: str  # in-app route, e.g. "#/approval/<id>"
    dedupe_key: str
    id: uuid.UUID | None = None
    attempts: int = 0

    def payload(self) -> dict[str, str]:
        # `tag` lets a later notification about the same thing replace this one.
        return {"category": self.category.value, "title": self.title, "body": self.body,
                "url": self.url, "tag": self.dedupe_key[:64]}


def approval_requested(approval_id: uuid.UUID, tool: str | None) -> Notification:
    what = "A plan" if tool == "approve_plan" else f"An action ({tool or 'unknown'})"
    return Notification(
        category=Category.APPROVAL,
        title="Approval needed",
        body=f"{what} is waiting for your passkey approval.",
        url=f"#/approval/{approval_id}",
        dedupe_key=f"approval:{approval_id}",
    )


def task_blocked(task_id: uuid.UUID, title: str, occurrence: str) -> Notification:
    """occurrence tells repeated blocks of the same task apart (release
    count and revision round)."""
    return Notification(
        category=Category.BLOCKED,
        title="Task blocked",
        body=f"{title or 'A task'} is blocked and needs a decision.",
        url=f"#/task/{task_id}",
        dedupe_key=f"blocked:{task_id}:{occurrence}",
    )


def budget_threshold(scope: str, scope_id: str, threshold: int, subject: str) -> Notification:
    reached = "reached its cap" if threshold >= 100 else f"passed {threshold}% of its cap"
    return Notification(
        category=Category.BUDGET,
        title="Budget threshold",
        body=f"The {scope} budget {scope_id} {reached}.",
        url="#/budget",
        dedupe_key=f"budget:{subject}:{threshold}",
    )


def task_accepted(task_id: uuid.UUID, title: str) -> Notification:
    return Notification(
        category=Category.COMPLETION,
        title="Task accepted",
        body=f"{title or 'A task'} was reviewed and accepted.",
        url=f"#/task/{task_id}",
        dedupe_key=f"accepted:{task_id}",
    )


def health_changed(component: str, healthy: bool, at: str) -> Notification:
    return Notification(
        category=Category.HEALTH,
        title="AI-COS recovered" if healthy else "AI-COS health alert",
        body=f"{component} is {'available again' if healthy else 'unavailable'}.",
        url="#/system",
        dedupe_key=f"health:{component}:{'up' if healthy else 'down'}:{at}",
    )


# Push services of the major browsers. Anything else is refused, so a stored
# endpoint cannot make the gateway call an arbitrary host.
_PUSH_HOSTS = ("fcm.googleapis.com", "web.push.apple.com")
_PUSH_HOST_SUFFIXES = (".push.services.mozilla.com", ".notify.windows.com")


def endpoint_allowed(endpoint: str) -> bool:
    parsed = urlsplit(endpoint)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.username:
        return False
    return host in _PUSH_HOSTS or host.endswith(_PUSH_HOST_SUFFIXES)
