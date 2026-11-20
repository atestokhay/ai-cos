"""PostgreSQL adapters for the Orchestrator. Runs with the `worker` role
(migrations 0035–0042 grant exactly these paths)."""

import json
import uuid
from datetime import timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, Engine, text

from core.contracts.records import RecordKind, RecordStatus, validate_payload
from core.foundation.ids import new_uuid7
from core.orchestrator.application.ports import AppliedTask, NewTask
from core.orchestrator.domain.entities import (
    Command,
    CommandType,
    Plan,
    PlanStatus,
    Project,
    ProjectStatus,
    SpecVersion,
)
from core.orchestrator.domain.planning import Analysis
from core.workflow_engine.domain.entities import Record, Task
from core.workflow_engine.infrastructure.sql_workflow import (
    _TASK_COLUMNS,
    _insert_record,
    _task,
    emit_event,
)

# Re-claim a command whose worker died while handling it.
_COMMAND_RECLAIM = "5 minutes"


def _uuid(value: object) -> uuid.UUID | None:
    if value is None or isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _plan(row) -> Plan:
    created = row.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return Plan(
        id=_uuid(row.id),
        project_id=_uuid(row.project_id),
        spec_version_id=_uuid(row.spec_version_id),
        task_graph=row.task_graph,
        budget_envelope=None if row.budget_envelope is None else Decimal(str(row.budget_envelope)),
        status=PlanStatus(row.status),
        approval_id=_uuid(row.approval_id),
        job_id=_uuid(row.job_id),
        created_at=created,
    )


_PLAN_COLUMNS = (
    "plan.id, plan.project_id, plan.spec_version_id, plan.task_graph, plan.budget_envelope, "
    "plan.status, plan.approval_id, plan.job_id, plan.created_at"
)
_TASK_COLUMNS_T = ", ".join(f"t.{c.strip()}" for c in _TASK_COLUMNS.split(","))

# uuid5 namespace for task ids derived from a plan's task keys.
_PLAN_TASK_NAMESPACE = uuid.UUID("0f6b2d3e-8c41-4f7a-a2c9-5d1e7b3c9a40")


class SqlOrchestratorStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # -- projects and specifications -------------------------------------
    def get_project(self, project_id: uuid.UUID) -> Project | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT id, name, status, spending_cap FROM project WHERE id = :id"),
                {"id": str(project_id)},
            ).one_or_none()
        if row is None:
            return None
        return Project(
            id=_uuid(row.id), name=row.name, status=ProjectStatus(row.status),
            spending_cap=None if row.spending_cap is None else Decimal(str(row.spending_cap)),
        )

    def set_project_status(
        self, project_id: uuid.UUID, status: ProjectStatus,
        only_from: tuple[ProjectStatus, ...] = (),
    ) -> bool:
        clause = " AND status = ANY(:from_)" if only_from else ""
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    "UPDATE project SET status = :status WHERE id = :id"
                    f"{clause} RETURNING id"
                ),
                {"id": str(project_id), "status": status.value,
                 "from_": [s.value for s in only_from]},
            ).one_or_none()
            if row is not None:
                emit_event(conn, "project.status_changed", f"project:{project_id}",
                           {"status": status.value})
        return row is not None

    def _spec(self, row) -> SpecVersion:
        return SpecVersion(id=_uuid(row.id), project_id=_uuid(row.project_id),
                           number=row.number, text=row.text, hash=row.hash)

    def latest_spec(self, project_id: uuid.UUID) -> SpecVersion | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT id, project_id, number, text, hash FROM spec_version "
                    "WHERE project_id = :id ORDER BY number DESC LIMIT 1"
                ),
                {"id": str(project_id)},
            ).one_or_none()
        return None if row is None else self._spec(row)

    def get_spec(self, spec_version_id: uuid.UUID) -> SpecVersion | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT id, project_id, number, text, hash FROM spec_version WHERE id = :id"),
                {"id": str(spec_version_id)},
            ).one_or_none()
        return None if row is None else self._spec(row)

    def clarification_history(self, project_id: uuid.UUID) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT question, answer, blocking FROM clarification "
                    "WHERE project_id = :id ORDER BY created_at"
                ),
                {"id": str(project_id)},
            ).all()
        return [{"question": r.question, "answer": r.answer, "blocking": r.blocking} for r in rows]

    def open_blocking_clarifications(self, project_id: uuid.UUID) -> int:
        """Unanswered blocking questions of the most recent analysis that asked any."""
        with self._engine.connect() as conn:
            return conn.execute(
                text(
                    """
                    SELECT count(*) FROM clarification
                    WHERE project_id = :id AND blocking AND answer IS NULL
                      AND job_id = (
                          SELECT job_id FROM clarification
                          WHERE project_id = :id AND job_id IS NOT NULL
                          ORDER BY created_at DESC LIMIT 1)
                    """
                ),
                {"id": str(project_id)},
            ).scalar_one()

    # -- analysis results --------------------------------------------------
    def analysis_exists_for_job(self, job_id: uuid.UUID) -> bool:
        with self._engine.connect() as conn:
            found = conn.execute(
                text(
                    "SELECT 1 FROM plan WHERE job_id = :j UNION ALL "
                    "SELECT 1 FROM clarification WHERE job_id = :j LIMIT 1"
                ),
                {"j": str(job_id)},
            ).one_or_none()
        return found is not None

    @staticmethod
    def _insert_clarifications(conn, project_id, job_id, analysis: Analysis) -> None:
        for c in analysis.clarifications:
            conn.execute(
                text(
                    "INSERT INTO clarification (id, project_id, question, blocking, job_id) "
                    "VALUES (:id, :p, :q, :b, :j)"
                ),
                {"id": str(new_uuid7()), "p": str(project_id), "q": c.question,
                 "b": c.blocking, "j": str(job_id)},
            )

    def save_clarifications(self, project_id: uuid.UUID, job_id: uuid.UUID, analysis: Analysis) -> None:
        with self._engine.begin() as conn:
            self._insert_clarifications(conn, project_id, job_id, analysis)
            emit_event(conn, "clarification.created", f"project:{project_id}",
                       {"count": len(analysis.clarifications)})

    def save_plan(
        self, *, plan_id: uuid.UUID, project_id: uuid.UUID, spec: SpecVersion,
        job_id: uuid.UUID, analysis: Analysis, rendered: str,
    ) -> None:
        with self._engine.begin() as conn:
            requirement_ids: dict[str, str] = {}
            requirements = []
            for r in analysis.requirements:
                rid = str(new_uuid7())
                requirement_ids[r.key] = rid
                kind = "assumption" if r.is_assumption else "quoted"
                conn.execute(
                    text(
                        "INSERT INTO requirement (id, spec_version_id, text, kind, quote, anchor_start) "
                        "VALUES (:id, :s, :t, :k, :q, :a)"
                    ),
                    {"id": rid, "s": str(spec.id), "t": r.text, "k": kind,
                     "q": r.quote, "a": r.anchor},
                )
                requirements.append({"id": rid, "key": r.key, "kind": kind, "text": r.text,
                                     "quote": r.quote})
            tasks = [
                {"key": t.key, "title": t.title, "department": t.department,
                 "acceptance_criteria": t.acceptance_criteria,
                 "requirements": [requirement_ids[k] for k in t.requirement_keys],
                 "depends_on": list(t.depends_on)}
                for t in analysis.tasks
            ]
            task_graph = {"brief": analysis.brief, "requirements": requirements,
                          "tasks": tasks, "rendered": rendered}
            # A newer plan replaces any the founder has not acted on.
            conn.execute(
                text(
                    "UPDATE plan SET status = 'superseded' WHERE project_id = :p "
                    "AND status IN ('proposed', 'awaiting_approval')"
                ),
                {"p": str(project_id)},
            )
            conn.execute(
                text(
                    "INSERT INTO plan (id, project_id, spec_version_id, brief, task_graph, "
                    "budget_envelope, estimates, status, job_id) VALUES (:id, :p, :s, :brief, "
                    "CAST(:graph AS jsonb), :budget, CAST(:est AS jsonb), 'proposed', :j)"
                ),
                {"id": str(plan_id), "p": str(project_id), "s": str(spec.id),
                 "brief": analysis.brief.get("goal", ""), "graph": json.dumps(task_graph),
                 "budget": analysis.budget_usd,
                 "est": json.dumps({"budget_usd": None if analysis.budget_usd is None
                                    else format(analysis.budget_usd, "f"),
                                    "notes": analysis.notes}),
                 "j": str(job_id)},
            )
            # Questions that do not block the plan are kept for the founder.
            self._insert_clarifications(conn, project_id, job_id, analysis)

    def plan_for_job(self, job_id: uuid.UUID) -> Plan | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(f"SELECT {_PLAN_COLUMNS} FROM plan WHERE job_id = :j"), {"j": str(job_id)}
            ).one_or_none()
        return None if row is None else _plan(row)

    def plans_in_status(self, status: PlanStatus) -> list[Plan]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(f"SELECT {_PLAN_COLUMNS} FROM plan WHERE status = :s ORDER BY created_at"),
                {"s": status.value},
            ).all()
        return [_plan(r) for r in rows]

    def set_plan_approval(self, plan_id: uuid.UUID, approval_id: uuid.UUID) -> bool:
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    "UPDATE plan SET approval_id = :a, status = 'awaiting_approval' "
                    "WHERE id = :id AND status IN ('proposed', 'awaiting_approval') RETURNING project_id"
                ),
                {"id": str(plan_id), "a": str(approval_id)},
            ).one_or_none()
            if row is not None:
                emit_event(conn, "plan.awaiting_approval", f"project:{row.project_id}",
                           {"plan_id": str(plan_id), "approval_id": str(approval_id)})
        return row is not None

    def set_plan_status(self, plan_id: uuid.UUID, expected: PlanStatus, new: PlanStatus) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text("UPDATE plan SET status = :n WHERE id = :id AND status = :e"),
                {"id": str(plan_id), "e": expected.value, "n": new.value},
            )
        return result.rowcount == 1

    def analysis_task_for_plan(self, plan: Plan) -> Task | None:
        if plan.job_id is None:
            return None
        with self._engine.connect() as conn:
            row = conn.execute(
                text(f"SELECT {_TASK_COLUMNS_T} FROM task t JOIN job j ON j.task_id = t.id "
                     "WHERE j.id = :j"),
                {"j": str(plan.job_id)},
            ).one_or_none()
        return None if row is None else _task(row)

    def apply_plan(self, plan: Plan, orchestrator_agent_id: uuid.UUID) -> list[AppliedTask] | None:
        with self._engine.begin() as conn:
            claimed = conn.execute(
                text(
                    "UPDATE plan SET status = 'applied' WHERE id = :id "
                    "AND status = 'awaiting_approval' RETURNING id"
                ),
                {"id": str(plan.id)},
            ).one_or_none()
            if claimed is None:
                return None
            applied: list[AppliedTask] = []
            ids: dict[str, uuid.UUID] = {}
            for t in plan.task_graph.get("tasks", []):
                task_id = uuid.uuid5(_PLAN_TASK_NAMESPACE, f"{plan.id}:{t['key']}")
                ids[t["key"]] = task_id
                specialist, manager = self._staff(conn, t["department"])
                conn.execute(
                    text(
                        "INSERT INTO task (id, project_id, plan_id, department, state, title, "
                        "acceptance_criteria, owner_agent_id, kind) VALUES (:id, :p, :plan, :d, "
                        "'proposed', :title, :ac, :owner, 'work')"
                    ),
                    {"id": str(task_id), "p": str(plan.project_id), "plan": str(plan.id),
                     "d": t["department"], "title": t["title"], "ac": t["acceptance_criteria"],
                     "owner": str(specialist)},
                )
                for requirement_id in t["requirements"]:
                    conn.execute(
                        text("INSERT INTO task_requirement (task_id, requirement_id) VALUES (:t, :r)"),
                        {"t": str(task_id), "r": requirement_id},
                    )
                payload = validate_payload(
                    RecordKind.TASK_ASSIGNMENT,
                    {"assignee": str(specialist), "plan_id": str(plan.id),
                     "requirement_ids": list(t["requirements"])},
                )
                _insert_record(conn, Record(
                    id=new_uuid7(), task_id=task_id, kind=RecordKind.TASK_ASSIGNMENT,
                    payload=payload, sender=str(orchestrator_agent_id), receiver=str(manager),
                    status=RecordStatus.RECORDED,
                ))
                emit_event(conn, "task.created", f"task:{task_id}",
                           {"project_id": str(plan.project_id), "department": t["department"],
                            "title": t["title"]})
                applied.append(AppliedTask(
                    task_id=task_id, key=t["key"], department=t["department"],
                    owner_agent_id=specialist, manager_agent_id=manager,
                    requirement_ids=tuple(t["requirements"]),
                ))
            for t in plan.task_graph.get("tasks", []):
                for dep in t.get("depends_on", []):
                    conn.execute(
                        text("INSERT INTO task_dependency (task_id, depends_on_task_id) VALUES (:t, :d)"),
                        {"t": str(ids[t["key"]]), "d": str(ids[dep])},
                    )
            conn.execute(
                text("UPDATE project SET status = 'in_progress', spending_cap = :cap WHERE id = :p"),
                {"p": str(plan.project_id), "cap": plan.budget_envelope},
            )
            emit_event(conn, "project.status_changed", f"project:{plan.project_id}",
                       {"status": "in_progress"})
        return applied

    @staticmethod
    def _staff(conn: Connection, department: str) -> tuple[uuid.UUID, uuid.UUID]:
        row = conn.execute(
            text(
                "SELECT d.manager_agent_id, (SELECT a.id FROM agent a WHERE a.role = 'specialist' "
                "AND a.department = d.key ORDER BY a.created_at, a.id LIMIT 1) AS specialist "
                "FROM department d WHERE d.key = :d"
            ),
            {"d": department},
        ).one_or_none()
        if row is None or row.manager_agent_id is None or row.specialist is None:
            raise ValueError(f"department '{department}' has no manager or specialist")
        return _uuid(row.specialist), _uuid(row.manager_agent_id)

    def applied_plans_with_analysis_in_review(self) -> list[Plan]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    f"SELECT {_PLAN_COLUMNS} FROM plan JOIN job j ON j.id = plan.job_id "
                    "JOIN task t ON t.id = j.task_id "
                    "WHERE plan.status = 'applied' AND t.state = 'in_review'"
                )
            ).all()
        return [_plan(r) for r in rows]

    # -- progress ------------------------------------------------------------
    def projects_ready_to_complete(self) -> list[uuid.UUID]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT p.id FROM project p WHERE p.status = 'in_progress'
                      AND EXISTS (SELECT 1 FROM task t WHERE t.project_id = p.id
                                  AND t.kind = 'work' AND t.state = 'accepted')
                      AND NOT EXISTS (SELECT 1 FROM task t WHERE t.project_id = p.id
                                  AND t.kind = 'work' AND t.state NOT IN ('accepted', 'cancelled'))
                      AND NOT EXISTS (SELECT 1 FROM plan pl WHERE pl.project_id = p.id
                                  AND pl.status IN ('proposed', 'awaiting_approval'))
                    """
                )
            ).scalars()
            return [_uuid(v) for v in rows]

    def accepted_work_without_history(self, limit: int) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT t.id, t.title, t.project_id,
                           (SELECT r.payload->>'summary' FROM record r WHERE r.task_id = t.id
                              AND r.kind = 'report' AND r.status <> 'rejected'
                            ORDER BY r.created_at DESC LIMIT 1) AS summary
                    FROM task t
                    WHERE t.state = 'accepted' AND t.kind = 'work'
                      -- Project memory needs a project; tasks without one would
                      -- otherwise stay first in line forever and starve the rest.
                      AND t.project_id IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM memory_entry m WHERE m.kind = 'task_history'
                                      AND m.source = 'task:' || t.id::text)
                    ORDER BY t.created_at LIMIT :n
                    """
                ),
                {"n": limit},
            ).all()
        return [{"task_id": r.id, "title": r.title, "project_id": r.project_id,
                 "summary": r.summary} for r in rows]

    def set_department_paused(self, department: str, paused: bool) -> bool:
        with self._engine.begin() as conn:
            row = conn.execute(
                text("UPDATE department SET paused = :p WHERE key = :k RETURNING key"),
                {"k": department, "p": paused},
            ).one_or_none()
            if row is not None:
                emit_event(conn, "department.paused" if paused else "department.resumed",
                           f"department:{department}", {})
        return row is not None

    def cancellable_tasks(self, project_id: uuid.UUID) -> list[Task]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(f"SELECT {_TASK_COLUMNS} FROM task WHERE project_id = :p "
                     "AND state IN ('proposed', 'ready', 'blocked', 'revision')"),
                {"p": str(project_id)},
            ).all()
        return [_task(r) for r in rows]

    def create_task(self, task: NewTask) -> bool:
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    "INSERT INTO task (id, project_id, department, state, title, "
                    "acceptance_criteria, owner_agent_id, kind) VALUES (:id, :p, :d, 'proposed', "
                    ":title, :ac, :owner, :kind) ON CONFLICT (id) DO NOTHING RETURNING id"
                ),
                {"id": str(task.id), "p": None if task.project_id is None else str(task.project_id),
                 "d": task.department, "title": task.title, "ac": task.acceptance_criteria,
                 "owner": str(task.owner_agent_id), "kind": task.kind.value},
            ).one_or_none()
            if row is not None:
                emit_event(conn, "task.created", f"task:{task.id}",
                           {"project_id": None if task.project_id is None else str(task.project_id),
                            "kind": task.kind.value, "title": task.title})
        return row is not None

    def last_founder_note(self, task_id: uuid.UUID) -> str | None:
        with self._engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT payload->>'text' FROM record WHERE task_id = :t AND kind = 'note' "
                    "AND sender = 'founder' ORDER BY created_at DESC LIMIT 1"
                ),
                {"t": str(task_id)},
            ).scalar_one_or_none()

    def plan_proposed_tasks(self) -> list[Task]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(f"SELECT {_TASK_COLUMNS_T} FROM task t JOIN plan p ON p.id = t.plan_id "
                     "WHERE t.state = 'proposed' AND p.status = 'applied' "
                     "ORDER BY t.created_at, t.id")
            ).all()
        return [_task(r) for r in rows]

    def reviewable_tasks(self) -> list[Task]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(f"SELECT {_TASK_COLUMNS} FROM task WHERE state = 'in_review' "
                     "AND kind = 'work' ORDER BY created_at, id")
            ).all()
        return [_task(r) for r in rows]

    def manager_for_department(self, department: str) -> uuid.UUID | None:
        with self._engine.connect() as conn:
            return _uuid(conn.execute(
                text("SELECT manager_agent_id FROM department WHERE key = :k"), {"k": department}
            ).scalar_one_or_none())

    def orchestrator_agent_id(self) -> uuid.UUID | None:
        with self._engine.connect() as conn:
            return _uuid(conn.execute(
                text("SELECT id FROM agent WHERE role = 'orchestrator' ORDER BY created_at, id LIMIT 1")
            ).scalar_one_or_none())

    # -- commands --------------------------------------------------------------
    def claim_received(self, limit: int) -> list[Command]:
        with self._engine.begin() as conn:
            rows = conn.execute(
                text(
                    f"""
                    UPDATE command SET processed_at = now()
                    WHERE id IN (
                        SELECT id FROM command WHERE status = 'received'
                          AND (processed_at IS NULL OR processed_at < now() - interval '{_COMMAND_RECLAIM}')
                        ORDER BY created_at LIMIT :n FOR UPDATE SKIP LOCKED)
                    RETURNING id, type, project_id, payload, created_at
                    """
                ),
                {"n": limit},
            ).all()
        rows = sorted(rows, key=lambda r: (r.created_at, str(r.id)))
        return [Command(id=_uuid(r.id), type=CommandType(r.type), project_id=_uuid(r.project_id),
                        payload=r.payload) for r in rows]

    def finish(self, command_id: uuid.UUID, processed: bool, result: dict[str, Any]) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE command SET status = :s, result = CAST(:r AS jsonb), "
                     "processed_at = now() WHERE id = :id"),
                {"id": str(command_id), "s": "processed" if processed else "rejected",
                 "r": json.dumps(result, default=str)},
            )

    # -- events --------------------------------------------------------------
    def emit(self, type_: str, subject: str, payload: dict[str, Any]) -> None:
        with self._engine.begin() as conn:
            emit_event(conn, type_, subject, payload)


class SqlPauseReader:
    """PausePort: the founder's department or project pause holds tasks back."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def pause_reason(self, task: Task) -> str | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT (SELECT paused FROM department WHERE key = :d) AS dept_paused, "
                    "(SELECT status FROM project WHERE id = :p) AS project_status"
                ),
                {"d": task.department, "p": None if task.project_id is None else str(task.project_id)},
            ).one()
        if row.dept_paused:
            return "department_paused"
        if row.project_status in ("paused", "cancelled"):
            return f"project_{row.project_status}"
        return None
