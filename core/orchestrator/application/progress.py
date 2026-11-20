"""Moving approved work along: tasks whose dependencies are accepted become
ready, finished work goes to its department manager for review, accepted work
is proposed as task history, and finished projects are closed."""

import logging

from core.agent_engine.application.ports import AgentStorePort
from core.memory_engine.application.use_cases import RecordMemory
from core.memory_engine.domain.entities import MemoryKind, MemoryScope, MemoryStatus
from core.memory_engine.domain.rules import MemoryRuleError
from core.orchestrator.application.ports import EventPort, JobEnqueuerPort, ProjectStorePort
from core.orchestrator.domain.entities import ProjectStatus
from core.workflow_engine.application.dependencies import MarkReady
from core.workflow_engine.application.ports import TaskStorePort
from core.workflow_engine.domain.exceptions import DependenciesNotAcceptedError, WorkflowError

_log = logging.getLogger(__name__)


class PromoteReadyTasks:
    """proposed → ready for a plan's tasks once every dependency is accepted."""

    def __init__(self, projects: ProjectStorePort, tasks: TaskStorePort) -> None:
        self._projects = projects
        self._mark_ready = MarkReady(tasks)

    def execute(self) -> int:
        promoted = 0
        for task in self._projects.plan_proposed_tasks():
            try:
                self._mark_ready.execute(task.id)
            except DependenciesNotAcceptedError:
                continue
            except WorkflowError as exc:
                _log.debug("orchestrator.promote_skipped task_id=%s error=%s", task.id, exc)
                continue
            promoted += 1
        return promoted


class DispatchReviews:
    """Independent review (business-rules §7 step 12): the department manager
    reviews its specialist's work in a separate run."""

    def __init__(
        self, projects: ProjectStorePort, agents: AgentStorePort, jobs: JobEnqueuerPort
    ) -> None:
        self._projects = projects
        self._agents = agents
        self._jobs = jobs

    def execute(self) -> int:
        created = 0
        for task in self._projects.reviewable_tasks():
            manager = self._projects.manager_for_department(task.department)
            version = None if manager is None else self._agents.active_version_for(manager)
            if version is None:
                _log.warning("orchestrator.no_reviewer task_id=%s department=%s",
                             task.id, task.department)
                continue
            if self._jobs.enqueue_review(task, version):
                created += 1
        return created


class CompleteProjects:
    def __init__(self, projects: ProjectStorePort, events: EventPort) -> None:
        self._projects = projects
        self._events = events

    def execute(self) -> int:
        completed = 0
        for project_id in self._projects.projects_ready_to_complete():
            if self._projects.set_project_status(
                project_id, ProjectStatus.COMPLETED, only_from=(ProjectStatus.IN_PROGRESS,)
            ):
                self._events.emit("project.completed", f"project:{project_id}", {})
                completed += 1
        return completed


class RecordAcceptedWork:
    """Accepted work is proposed as task history; the founder approves it
    before other agents retrieve it (no automatic promotion, §13)."""

    def __init__(self, projects: ProjectStorePort, record_memory: RecordMemory) -> None:
        self._projects = projects
        self._record_memory = record_memory

    def execute(self) -> int:
        author = self._projects.orchestrator_agent_id()
        recorded = 0
        for row in self._projects.accepted_work_without_history(20):
            if row.get("project_id") is None:
                continue
            content = f"{row['title']}\n{row.get('summary') or ''}".strip()
            try:
                entry = self._record_memory.execute(
                    kind=MemoryKind.TASK_HISTORY,
                    scope=MemoryScope.PROJECT,
                    scope_id=str(row["project_id"]),
                    content=content,
                    source=f"task:{row['task_id']}",
                    author=str(author),
                    status=MemoryStatus.PROPOSED,
                )
            except MemoryRuleError as exc:
                _log.warning("orchestrator.history_skipped task_id=%s error=%s", row["task_id"], exc)
                continue
            recorded += int(entry is not None)
        return recorded
