"""Founder commands (api-spec §3.1). The API stores each command as a typed
record; this step, in the worker, carries it out. Control commands are
structured actions applied through the task state machine — never a model's
interpretation of text."""

import logging
import uuid
from collections.abc import Callable
from typing import Any

from core.contracts.records import RecordKind, ReviewDecision
from core.orchestrator.application.ports import (
    CommandStorePort,
    EventPort,
    NewTask,
    ProjectStorePort,
)
from core.orchestrator.domain.entities import FOUNDER, Command, CommandType, ProjectStatus
from core.workflow_engine.application.dependencies import MarkReady
from core.workflow_engine.application.ports import TaskStorePort
from core.workflow_engine.application.records import SubmitRecord
from core.workflow_engine.domain.entities import Task, TaskKind
from core.workflow_engine.domain.exceptions import WorkflowError
from core.workflow_engine.domain.states import TaskState

_log = logging.getLogger(__name__)

# Command → task ids are derived, so a re-processed command finds its task.
_TASK_NAMESPACE = uuid.UUID("6c1f4b8e-3f0e-4d2a-9b7a-2f6f6c0e9a11")
ORCHESTRATOR_DEPARTMENT = "orchestrator"


class CommandRejectedError(Exception):
    pass


def task_id_for_command(command_id: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(_TASK_NAMESPACE, f"command:{command_id}")


class ProcessCommands:
    def __init__(
        self,
        *,
        commands: CommandStorePort,
        projects: ProjectStorePort,
        tasks: TaskStorePort,
        submit_record: SubmitRecord,
        events: EventPort,
    ) -> None:
        self._commands = commands
        self._projects = projects
        self._tasks = tasks
        self._submit_record = submit_record
        self._events = events
        self._mark_ready = MarkReady(tasks)
        self._handlers: dict[CommandType, Callable[[Command], dict[str, Any]]] = {
            CommandType.NEW_PROJECT: self._analyse,
            CommandType.AMEND_PROJECT: self._analyse,
            CommandType.ANSWER_CLARIFICATION: self._answered,
            CommandType.QUESTION: self._question,
            CommandType.CONTROL: self._control,
        }

    def execute(self) -> int:
        processed = 0
        for command in self._commands.claim_received(10):
            try:
                result = self._handlers[command.type](command)
            except (CommandRejectedError, WorkflowError) as exc:
                self._commands.finish(command.id, False, {"error": str(exc)})
                self._events.emit("command.rejected", f"command:{command.id}", {"error": str(exc)})
                _log.warning("orchestrator.command_rejected id=%s error=%s", command.id, exc)
            else:
                self._commands.finish(command.id, True, result)
                self._events.emit("command.processed", f"command:{command.id}", result)
            processed += 1
        return processed

    # -- helpers ---------------------------------------------------------------
    def _orchestrator(self) -> uuid.UUID:
        agent_id = self._projects.orchestrator_agent_id()
        if agent_id is None:
            raise CommandRejectedError("no Orchestrator agent is defined")
        return agent_id

    def _create_ready(self, task: NewTask) -> uuid.UUID:
        self._projects.create_task(task)
        current = self._tasks.get(task.id)
        if current is not None and current.state is TaskState.PROPOSED:
            self._mark_ready.execute(task.id)
        return task.id

    def _task(self, payload: dict[str, Any]) -> Task:
        try:
            task_id = uuid.UUID(str(payload.get("target_id")))
        except ValueError as exc:
            raise CommandRejectedError("target_id is not a task id") from exc
        task = self._tasks.get(task_id)
        if task is None:
            raise CommandRejectedError(f"task {task_id} does not exist")
        return task

    # -- handlers --------------------------------------------------------------
    def _analyse(self, command: Command) -> dict[str, Any]:
        if command.project_id is None:
            raise CommandRejectedError("a specification command needs a project")
        project = self._projects.get_project(command.project_id)
        if project is None:
            raise CommandRejectedError(f"project {command.project_id} does not exist")
        if project.status is ProjectStatus.CANCELLED:
            raise CommandRejectedError("the project is cancelled")
        spec = self._projects.latest_spec(project.id)
        if spec is None:
            raise CommandRejectedError("the project has no specification")
        task_id = self._create_ready(
            NewTask(
                id=task_id_for_command(command.id),
                kind=TaskKind.ANALYSIS,
                title=f"Analyse specification v{spec.number}",
                acceptance_criteria=(
                    "Every requirement is quoted from the specification or flagged as an "
                    "assumption; ambiguities are asked as clarifications; the plan's tasks "
                    "each cite at least one requirement."
                ),
                owner_agent_id=self._orchestrator(),
                department=ORCHESTRATOR_DEPARTMENT,
                project_id=project.id,
            )
        )
        self._projects.set_project_status(project.id, ProjectStatus.ANALYSIS)
        return {"task_id": str(task_id), "spec_version": spec.number}

    def _answered(self, command: Command) -> dict[str, Any]:
        if command.project_id is None:
            raise CommandRejectedError("a clarification answer needs a project")
        remaining = self._projects.open_blocking_clarifications(command.project_id)
        released = []
        if remaining == 0:
            for task in self._tasks.list_in_states([TaskState.BLOCKED]):
                if task.project_id == command.project_id and task.kind is TaskKind.ANALYSIS:
                    if self._tasks.release(task.id, TaskState.BLOCKED):
                        released.append(str(task.id))
            self._projects.set_project_status(command.project_id, ProjectStatus.ANALYSIS)
        return {"open_blocking_questions": remaining, "released_tasks": released}

    def _question(self, command: Command) -> dict[str, Any]:
        text = str(command.payload.get("text", "")).strip()
        if not text:
            raise CommandRejectedError("the question is empty")
        task_id = self._create_ready(
            NewTask(
                id=task_id_for_command(command.id),
                kind=TaskKind.QUESTION,
                title=f"Question: {text[:80]}",
                acceptance_criteria=f"Answer the founder's question:\n{text}",
                owner_agent_id=self._orchestrator(),
                department=ORCHESTRATOR_DEPARTMENT,
                project_id=command.project_id,
            )
        )
        return {"task_id": str(task_id)}

    def _control(self, command: Command) -> dict[str, Any]:
        payload = command.payload
        action = payload.get("action")
        target_type = payload.get("target_type")
        handler = {
            ("task", "cancel"): self._cancel_task,
            ("task", "retry"): self._retry_task,
            ("task", "note"): self._note,
            ("task", "accept"): self._founder_review,
            ("task", "request_changes"): self._founder_review,
            ("project", "pause"): self._project_status,
            ("project", "resume"): self._project_status,
            ("project", "cancel"): self._cancel_project,
            ("department", "pause"): self._department,
            ("department", "resume"): self._department,
        }.get((target_type, action))
        if handler is None:
            raise CommandRejectedError(f"unsupported control action {target_type}.{action}")
        return handler(payload)

    def _cancel_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        task = self._task(payload)
        if task.state in (TaskState.RUNNING, TaskState.IN_REVIEW):
            raise CommandRejectedError(
                f"a {task.state.value} task cannot be cancelled; wait for its run to end "
                "or use the emergency stop"
            )
        if not self._tasks.transition(task.id, task.state, TaskState.CANCELLED):
            raise CommandRejectedError(f"task {task.id} changed state; try again")
        return {"task_id": str(task.id), "state": "cancelled"}

    def _retry_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        task = self._task(payload)
        if task.state not in (TaskState.BLOCKED, TaskState.FAILED):
            raise CommandRejectedError(f"only blocked or failed tasks can be retried, not {task.state.value}")
        if not self._tasks.release(task.id, task.state):
            raise CommandRejectedError(f"task {task.id} changed state; try again")
        return {"task_id": str(task.id), "state": "ready"}

    def _note(self, payload: dict[str, Any]) -> dict[str, Any]:
        task = self._task(payload)
        record = self._submit_record.execute(
            task.id, RecordKind.NOTE, {"text": str(payload.get("text", ""))}, sender=FOUNDER
        )
        return {"task_id": str(task.id), "record_id": str(record.id)}

    def _founder_review(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The founder's own review of a task in review: a question's answer, or
        any work task whose manager review could not complete. The analysis
        task is reviewed only through the plan approval."""
        task = self._task(payload)
        if task.kind is TaskKind.ANALYSIS:
            raise CommandRejectedError("a plan is accepted or rejected through its approval")
        decision = (
            ReviewDecision.APPROVED if payload.get("action") == "accept"
            else ReviewDecision.CHANGES_REQUESTED
        )
        record = self._submit_record.execute(
            task.id,
            RecordKind.REVIEW_RESULT,
            {"decision": decision.value, "comments": str(payload.get("text", ""))},
            sender=FOUNDER,
        )
        return {"task_id": str(task.id), "record_id": str(record.id), "decision": decision.value}

    def _project_id(self, payload: dict[str, Any]) -> uuid.UUID:
        try:
            project_id = uuid.UUID(str(payload.get("target_id")))
        except ValueError as exc:
            raise CommandRejectedError("target_id is not a project id") from exc
        if self._projects.get_project(project_id) is None:
            raise CommandRejectedError(f"project {project_id} does not exist")
        return project_id

    def _project_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        project_id = self._project_id(payload)
        if payload["action"] == "pause":
            ok = self._projects.set_project_status(
                project_id, ProjectStatus.PAUSED,
                only_from=(ProjectStatus.ANALYSIS, ProjectStatus.CLARIFICATION,
                           ProjectStatus.AWAITING_APPROVAL, ProjectStatus.IN_PROGRESS),
            )
        else:
            ok = self._projects.set_project_status(
                project_id, ProjectStatus.IN_PROGRESS, only_from=(ProjectStatus.PAUSED,)
            )
        if not ok:
            raise CommandRejectedError(f"the project cannot be {payload['action']}d from its current status")
        return {"project_id": str(project_id), "action": payload["action"]}

    def _cancel_project(self, payload: dict[str, Any]) -> dict[str, Any]:
        project_id = self._project_id(payload)
        cancelled = []
        for task in self._projects.cancellable_tasks(project_id):
            if self._tasks.transition(task.id, task.state, TaskState.CANCELLED):
                cancelled.append(str(task.id))
        self._projects.set_project_status(project_id, ProjectStatus.CANCELLED)
        return {"project_id": str(project_id), "cancelled_tasks": cancelled}

    def _department(self, payload: dict[str, Any]) -> dict[str, Any]:
        department = str(payload.get("target_id", ""))
        if not self._projects.set_department_paused(department, payload["action"] == "pause"):
            raise CommandRejectedError(f"department '{department}' does not exist")
        return {"department": department, "paused": payload["action"] == "pause"}
