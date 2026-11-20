"""Write records and evidence. Records can move a task; only this code does."""

import logging
import uuid
from typing import Any

from core.contracts.records import (
    EvidenceKind,
    RecordKind,
    RecordStatus,
    ReviewDecision,
    validate_payload,
)
from core.foundation.ids import new_uuid7
from core.workflow_engine.application.ports import (
    EvidenceStorePort,
    RecordStorePort,
    TaskNotifierPort,
    TaskStorePort,
)
from core.workflow_engine.domain.entities import Evidence, Record, Task
from core.workflow_engine.domain.exceptions import (
    ConcurrentTransitionError,
    InvalidTransitionError,
    RecordValidationError,
    TaskNotFoundError,
)
from core.workflow_engine.domain.rules import decide_review
from core.workflow_engine.domain.states import TaskState

_log = logging.getLogger(__name__)


class RecordEvidence:
    def __init__(self, tasks: TaskStorePort, evidence: EvidenceStorePort) -> None:
        self._tasks = tasks
        self._evidence = evidence

    def execute(
        self,
        task_id: uuid.UUID,
        kind: EvidenceKind,
        source: str,
        reference: str,
        content_hash: str,
        exit_code: int | None = None,
    ) -> Evidence:
        if self._tasks.get(task_id) is None:
            raise TaskNotFoundError(task_id)
        evidence = Evidence(
            id=new_uuid7(),
            task_id=task_id,
            kind=kind,
            source=source,
            reference=reference,
            hash=content_hash,
            exit_code=exit_code,
        )
        self._evidence.add(evidence)
        return evidence


class SubmitRecord:
    """Validate and store a record, applying its effect on the task.

    - Report: stored. Its sender counts as an author of the task.
    - ReviewRequest: stored.
    - Blocked: running → blocked.
    - ReviewResult: in_review → accepted / revision / blocked (rules.decide_review).

    A payload that fails schema validation is not stored at all. A valid record
    that breaks a rule is stored with status `rejected`, then the rule's error
    is raised. The payload never names a task state: the state is decided here.
    """

    def __init__(
        self,
        tasks: TaskStorePort,
        records: RecordStorePort,
        evidence: EvidenceStorePort,
        notifier: TaskNotifierPort | None = None,
    ) -> None:
        self._tasks = tasks
        self._records = records
        self._evidence = evidence
        self._notifier = notifier

    def execute(
        self,
        task_id: uuid.UUID,
        kind: RecordKind,
        payload: dict[str, Any],
        sender: str,
        receiver: str | None = None,
        run_id: uuid.UUID | None = None,
    ) -> Record:
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if not sender:
            raise RecordValidationError("a record needs a sender")
        try:
            validated = validate_payload(kind, payload)
        except ValueError as exc:
            raise RecordValidationError(str(exc)) from exc

        def record(status: RecordStatus) -> Record:
            return Record(
                id=new_uuid7(),
                task_id=task_id,
                kind=kind,
                payload=validated,
                sender=sender,
                receiver=receiver,
                run_id=run_id,
                status=status,
            )

        if kind is RecordKind.BLOCKED:
            return self._blocked(task, record)
        if kind is RecordKind.REVIEW_RESULT:
            return self._review_result(task, record, validated, sender)
        stored = record(RecordStatus.RECORDED)
        self._records.append(stored)
        return stored

    def _blocked(self, task: Task, record) -> Record:
        if task.state is not TaskState.RUNNING:
            self._records.append(record(RecordStatus.REJECTED))
            raise InvalidTransitionError(task.state.value, TaskState.BLOCKED.value)
        applied = record(RecordStatus.APPLIED)
        if not self._records.append_with_transition(
            applied, TaskState.RUNNING, TaskState.BLOCKED
        ):
            raise ConcurrentTransitionError(f"task {task.id} is no longer running")
        if self._notifier is not None:
            self._notifier.task_blocked(task, applied.payload.get("reason", ""))
        return applied

    def _review_result(self, task: Task, record, payload: dict, sender: str) -> Record:
        outcome = decide_review(
            task_state=task.state,
            revision_round=task.revision_round,
            reviewer=sender,
            authors=self._records.authors(task.id),
            has_evidence=self._evidence.exists_for(task.id),
            decision=ReviewDecision(payload["decision"]),
        )
        if outcome.error is not None:
            self._records.append(record(RecordStatus.REJECTED))
            raise outcome.error

        applied = record(RecordStatus.APPLIED)
        if not self._records.append_with_transition(
            applied, TaskState.IN_REVIEW, outcome.next_state, outcome.revision_round
        ):
            raise ConcurrentTransitionError(f"task {task.id} is no longer in review")
        if self._notifier is not None:
            if outcome.next_state is TaskState.ACCEPTED:
                self._notifier.task_accepted(task)
            elif outcome.next_state is TaskState.BLOCKED:
                # Two revision rounds used up: the escalation is a blocked task.
                self._notifier.task_blocked(task, "revision limit reached")
        if outcome.escalate:
            # TODO(orchestrator): write an Escalation record to the Orchestrator
            # (business-rules §4.3). That record type belongs to a later group.
            _log.error(
                "workflow.revision_limit_reached task_id=%s rounds=%s state=blocked",
                task.id,
                task.revision_round,
            )
        return applied
