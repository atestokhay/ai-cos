import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from core.contracts.approvals import ApprovalState
from core.orchestrator.domain.entities import (
    Command,
    Plan,
    PlanStatus,
    Project,
    ProjectStatus,
    SpecVersion,
)
from core.orchestrator.domain.planning import Analysis
from core.workflow_engine.domain.entities import Task, TaskKind


@dataclass(frozen=True)
class NewTask:
    """A task the Orchestrator creates outside a plan (analysis, question)."""

    id: uuid.UUID
    kind: TaskKind
    title: str
    acceptance_criteria: str
    owner_agent_id: uuid.UUID
    department: str
    project_id: uuid.UUID | None


@dataclass(frozen=True)
class AppliedTask:
    task_id: uuid.UUID
    key: str
    department: str
    owner_agent_id: uuid.UUID
    manager_agent_id: uuid.UUID
    requirement_ids: tuple[str, ...]


class ProjectStorePort(Protocol):
    def get_project(self, project_id: uuid.UUID) -> Project | None: ...
    def set_project_status(
        self, project_id: uuid.UUID, status: ProjectStatus, only_from: tuple[ProjectStatus, ...] = ()
    ) -> bool:
        """Set the status; when only_from is given, only from one of those."""
        ...

    def latest_spec(self, project_id: uuid.UUID) -> SpecVersion | None: ...
    def get_spec(self, spec_version_id: uuid.UUID) -> SpecVersion | None: ...
    def clarification_history(self, project_id: uuid.UUID) -> list[dict[str, Any]]: ...
    def open_blocking_clarifications(self, project_id: uuid.UUID) -> int: ...

    def analysis_exists_for_job(self, job_id: uuid.UUID) -> bool: ...
    def save_clarifications(
        self, project_id: uuid.UUID, job_id: uuid.UUID, analysis: Analysis
    ) -> None: ...
    def save_plan(
        self,
        *,
        plan_id: uuid.UUID,
        project_id: uuid.UUID,
        spec: SpecVersion,
        job_id: uuid.UUID,
        analysis: Analysis,
        rendered: str,
    ) -> None:
        """Requirements, non-blocking clarifications and the plan (proposed), in
        one transaction. Earlier unapplied plans of the project are superseded."""
        ...

    def plan_for_job(self, job_id: uuid.UUID) -> Plan | None: ...
    def plans_in_status(self, status: PlanStatus) -> list[Plan]: ...
    def set_plan_approval(self, plan_id: uuid.UUID, approval_id: uuid.UUID) -> bool: ...
    def set_plan_status(self, plan_id: uuid.UUID, expected: PlanStatus, new: PlanStatus) -> bool: ...
    def analysis_task_for_plan(self, plan: Plan) -> Task | None: ...
    def apply_plan(
        self, plan: Plan, orchestrator_agent_id: uuid.UUID
    ) -> list[AppliedTask] | None:
        """In one transaction: mark the plan applied (only from
        awaiting_approval), create its tasks with requirement links,
        dependencies and TaskAssignment records, and move the project to
        in_progress. None if the plan was not awaiting approval."""
        ...

    def applied_plans_with_analysis_in_review(self) -> list[Plan]: ...
    def projects_ready_to_complete(self) -> list[uuid.UUID]: ...
    def accepted_work_without_history(self, limit: int) -> list[dict[str, Any]]: ...
    def set_department_paused(self, department: str, paused: bool) -> bool: ...
    def cancellable_tasks(self, project_id: uuid.UUID) -> list[Task]: ...
    def create_task(self, task: NewTask) -> bool:
        """Insert a task in `proposed`; False if one with this id exists."""
        ...

    def last_founder_note(self, task_id: uuid.UUID) -> str | None: ...
    def plan_proposed_tasks(self) -> list[Task]:
        """Proposed tasks of applied plans, oldest first."""
        ...

    def reviewable_tasks(self) -> list[Task]:
        """Work tasks in review."""
        ...

    def manager_for_department(self, department: str) -> uuid.UUID | None: ...
    def orchestrator_agent_id(self) -> uuid.UUID | None: ...


class CommandStorePort(Protocol):
    def claim_received(self, limit: int) -> list[Command]:
        """Received commands this worker now holds (re-claimable after a crash)."""
        ...

    def finish(self, command_id: uuid.UUID, processed: bool, result: dict[str, Any]) -> None: ...


class EventPort(Protocol):
    def emit(self, type_: str, subject: str, payload: dict[str, Any]) -> None: ...


class ApprovalGatewayPort(Protocol):
    """Approvals live in the gateway (governance role). The worker can open
    one for an L3 action, read it and consume it — never approve it."""

    def open(self, tool: str, payload: dict[str, Any], requested_by: str,
             expiry_minutes: int) -> ApprovalState: ...
    def state(self, approval_id: uuid.UUID) -> ApprovalState | None: ...
    def consume(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> ApprovalState:
        """Raises ApprovalNotConsumableError if the gateway refuses."""
        ...


class ApprovalNotConsumableError(Exception):
    pass


class JobEnqueuerPort(Protocol):
    def enqueue_review(self, task: Task, manager_version_id: uuid.UUID) -> bool:
        """Enqueue the review job for the task's current round; False if it
        already existed."""
        ...


__all__ = ["Decimal"]
