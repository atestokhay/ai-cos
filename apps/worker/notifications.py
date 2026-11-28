"""TaskNotifierPort for the worker: a Blocked record or an accepted review
becomes a notification in the outbox; the gateway delivers it. The worker
holds no push key."""

from core.notifications.application.use_cases import Notify
from core.notifications.domain.notifications import task_accepted, task_blocked
from core.workflow_engine.domain.entities import Task


class TaskNotifier:
    def __init__(self, notify: Notify) -> None:
        self._notify = notify

    def task_blocked(self, task: Task, reason: str) -> None:
        occurrence = f"{task.dispatch_seq}.{task.revision_round}"
        self._notify(task_blocked(task.id, task.title, occurrence))

    def task_accepted(self, task: Task) -> None:
        self._notify(task_accepted(task.id, task.title))
