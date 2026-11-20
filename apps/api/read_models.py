"""Read models for the PWA (app role). Answered from records, without a model
call (api-spec §3.1). Step traces are redacted: kind, sequence and usage only."""

import difflib
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, text


def _json(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _rows(result) -> list[dict[str, Any]]:
    return [{k: _json(v) for k, v in row._mapping.items()} for row in result]


def _row(result) -> dict[str, Any] | None:
    row = result.one_or_none()
    return None if row is None else {k: _json(v) for k, v in row._mapping.items()}


_TASK_COST = (
    "(SELECT COALESCE(SUM(c.cost_usd), 0) FROM cost_ledger c JOIN run r ON r.id = c.run_id "
    "JOIN job j ON j.id = r.job_id WHERE j.task_id = t.id)"
)


class ReadModels:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _all(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            return _rows(conn.execute(text(sql), params))

    def _one(self, sql: str, **params: Any) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            return _row(conn.execute(text(sql), params))

    # -- projects -------------------------------------------------------------
    def projects(self) -> list[dict[str, Any]]:
        return self._all(
            """
            SELECT p.id, p.name, p.business_line, p.status, p.spending_cap, p.created_at,
                   (SELECT max(number) FROM spec_version s WHERE s.project_id = p.id) AS spec_version,
                   (SELECT count(*) FROM task t WHERE t.project_id = p.id AND t.kind = 'work') AS tasks,
                   (SELECT count(*) FROM task t WHERE t.project_id = p.id AND t.kind = 'work'
                      AND t.state = 'accepted') AS accepted,
                   (SELECT COALESCE(SUM(c.cost_usd), 0) FROM cost_ledger c JOIN run r ON r.id = c.run_id
                      JOIN job j ON j.id = r.job_id JOIN task t ON t.id = j.task_id
                      WHERE t.project_id = p.id) AS spent
            FROM project p ORDER BY p.created_at DESC
            """
        )

    def project(self, project_id: uuid.UUID) -> dict[str, Any] | None:
        pid = str(project_id)
        project = self._one(
            "SELECT id, name, business_line, status, spending_cap, owner, created_at "
            "FROM project WHERE id = :p", p=pid,
        )
        if project is None:
            return None
        project["specs"] = self._all(
            "SELECT id, number, hash, author, created_at, length(text) AS length "
            "FROM spec_version WHERE project_id = :p ORDER BY number DESC", p=pid,
        )
        plans = self._all(
            "SELECT id, status, approval_id, budget_envelope, estimates, task_graph, created_at, "
            "spec_version_id FROM plan WHERE project_id = :p ORDER BY created_at DESC", p=pid,
        )
        project["plans"] = [
            {k: v for k, v in plan.items() if k != "task_graph"}
            | {"brief": (plan["task_graph"] or {}).get("brief"),
               "rendered": (plan["task_graph"] or {}).get("rendered"),
               "planned_tasks": len((plan["task_graph"] or {}).get("tasks", []))}
            for plan in plans
        ]
        current = next((p for p in plans if p["status"] in ("applied", "awaiting_approval", "proposed")), None)
        requirement_ids = [r["id"] for r in ((current or {}).get("task_graph") or {}).get("requirements", [])]
        project["requirements"] = self._all(
            """
            SELECT r.id, r.text, r.kind, r.quote, r.anchor_start, r.status,
                   COALESCE(json_agg(json_build_object('task_id', t.id, 'title', t.title,
                            'state', t.state)) FILTER (WHERE t.id IS NOT NULL), '[]') AS tasks,
                   EXISTS (SELECT 1 FROM task_requirement tr2 JOIN evidence e ON e.task_id = tr2.task_id
                           WHERE tr2.requirement_id = r.id) AS has_evidence
            FROM requirement r
            LEFT JOIN task_requirement tr ON tr.requirement_id = r.id
            LEFT JOIN task t ON t.id = tr.task_id
            WHERE r.id = ANY(CAST(:ids AS uuid[]))
            GROUP BY r.id ORDER BY r.created_at
            """, ids=requirement_ids,
        ) if requirement_ids else []
        project["clarifications"] = self._all(
            "SELECT id, question, blocking, answer, created_at, answered_at FROM clarification "
            "WHERE project_id = :p ORDER BY created_at DESC", p=pid,
        )
        project["tasks"] = self.tasks(project_id=project_id)
        project["cost"] = {
            "by_department": self._all(
                "SELECT t.department, COALESCE(SUM(c.cost_usd), 0) AS cost FROM cost_ledger c "
                "JOIN run r ON r.id = c.run_id JOIN job j ON j.id = r.job_id "
                "JOIN task t ON t.id = j.task_id WHERE t.project_id = :p GROUP BY t.department "
                "ORDER BY cost DESC", p=pid,
            ),
            "by_tier": self._all(
                "SELECT m.tier, COALESCE(SUM(c.cost_usd), 0) AS cost FROM cost_ledger c "
                "JOIN model_registry m ON m.model_id = c.model_id JOIN run r ON r.id = c.run_id "
                "JOIN job j ON j.id = r.job_id JOIN task t ON t.id = j.task_id "
                "WHERE t.project_id = :p GROUP BY m.tier", p=pid,
            ),
        }
        project["timeline"] = self.events(subject_like=f"%{pid}%", limit=100)
        project["evidence"] = self._all(
            "SELECT e.id, e.task_id, t.title, e.kind, e.source, e.reference, e.hash, e.created_at "
            "FROM evidence e JOIN task t ON t.id = e.task_id WHERE t.project_id = :p "
            "ORDER BY e.created_at DESC", p=pid,
        )
        return project

    def spec(self, project_id: uuid.UUID, number: int) -> dict[str, Any] | None:
        spec = self._one(
            "SELECT id, number, text, hash, author, created_at FROM spec_version "
            "WHERE project_id = :p AND number = :n", p=str(project_id), n=number,
        )
        if spec is None:
            return None
        previous = self._one(
            "SELECT text FROM spec_version WHERE project_id = :p AND number = :n",
            p=str(project_id), n=number - 1,
        )
        spec["diff"] = None if previous is None else "\n".join(difflib.unified_diff(
            previous["text"].splitlines(), spec["text"].splitlines(),
            f"v{number - 1}", f"v{number}", lineterm="",
        ))
        return spec

    # -- tasks ----------------------------------------------------------------
    def tasks(self, project_id: uuid.UUID | None = None, state: str | None = None,
              limit: int = 300) -> list[dict[str, Any]]:
        clauses, params = [], {"limit": limit}
        if project_id is not None:
            clauses.append("t.project_id = :p")
            params["p"] = str(project_id)
        if state:
            clauses.append("t.state = :s")
            params["s"] = state
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self._all(
            f"""
            SELECT t.id, t.title, t.kind, t.department, t.state, t.revision_round, t.project_id,
                   p.name AS project_name, t.created_at, t.owner_agent_id, {_TASK_COST} AS cost
            FROM task t LEFT JOIN project p ON p.id = t.project_id {where}
            ORDER BY t.created_at DESC LIMIT :limit
            """, **params,
        )

    def task(self, task_id: uuid.UUID) -> dict[str, Any] | None:
        tid = str(task_id)
        task = self._one(
            f"""
            SELECT t.id, t.title, t.kind, t.department, t.state, t.acceptance_criteria,
                   t.revision_round, t.dispatch_seq, t.project_id, p.name AS project_name,
                   t.plan_id, t.owner_agent_id, a.role AS owner_role, t.created_at,
                   {_TASK_COST} AS cost
            FROM task t LEFT JOIN project p ON p.id = t.project_id
            LEFT JOIN agent a ON a.id = t.owner_agent_id WHERE t.id = :t
            """, t=tid,
        )
        if task is None:
            return None
        task["records"] = self._all(
            "SELECT id, kind, payload, sender, receiver, status, run_id, created_at FROM record "
            "WHERE task_id = :t ORDER BY created_at, id", t=tid,
        )
        task["evidence"] = self._all(
            "SELECT id, kind, source, reference, hash, exit_code, created_at FROM evidence "
            "WHERE task_id = :t ORDER BY created_at", t=tid,
        )
        task["requirements"] = self._all(
            "SELECT r.id, r.text, r.kind, r.quote FROM task_requirement tr "
            "JOIN requirement r ON r.id = tr.requirement_id WHERE tr.task_id = :t", t=tid,
        )
        task["dependencies"] = self._all(
            "SELECT d.depends_on_task_id AS id, t.title, t.state FROM task_dependency d "
            "JOIN task t ON t.id = d.depends_on_task_id WHERE d.task_id = :t", t=tid,
        )
        jobs = self._all(
            "SELECT id, type, state, attempt_count, max_attempts, pinned_agent_version, created_at "
            "FROM job WHERE task_id = :t ORDER BY created_at", t=tid,
        )
        for job in jobs:
            job["runs"] = self._all(
                """
                SELECT r.id, r.state, r.started_at, r.ended_at, r.steps_used,
                       (SELECT COALESCE(SUM(cost_usd), 0) FROM cost_ledger c WHERE c.run_id = r.id) AS cost,
                       COALESCE((SELECT json_agg(json_build_object('sequence', s.sequence, 'kind', s.kind,
                                 'usage', s.usage, 'at', s.created_at) ORDER BY s.sequence)
                                 FROM step s WHERE s.run_id = r.id), '[]') AS steps
                FROM run r WHERE r.job_id = :j ORDER BY r.created_at
                """, j=job["id"],
            )
        task["jobs"] = jobs
        return task

    # -- inbox and today ------------------------------------------------------
    def inbox(self) -> dict[str, Any]:
        return {
            "clarifications": self._all(
                "SELECT c.id, c.question, c.blocking, c.project_id, p.name AS project_name, c.created_at "
                "FROM clarification c JOIN project p ON p.id = c.project_id "
                "WHERE c.answer IS NULL AND p.status NOT IN ('cancelled', 'completed') "
                "ORDER BY c.blocking DESC, c.created_at"
            ),
            "reviews": self._all(
                "SELECT t.id, t.title, t.kind, t.department, t.project_id, t.created_at FROM task t "
                "WHERE t.state = 'in_review' AND t.kind = 'question' ORDER BY t.created_at"
            ),
            "blocked": self.tasks(state="blocked", limit=50),
            "failed": self.tasks(state="failed", limit=50),
            "stalled_reviews": self._all(
                "SELECT t.id, t.title, t.department, t.project_id FROM task t "
                "WHERE t.state = 'in_review' AND t.kind = 'work' AND EXISTS (SELECT 1 FROM job j "
                "WHERE j.task_id = t.id AND j.type = 'task_review' AND j.state IN ('failed', 'dead'))"
            ),
        }

    def overview(self) -> dict[str, Any]:
        counts = self._all("SELECT state, count(*) AS n FROM task GROUP BY state")
        now = datetime.now(timezone.utc)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        month = day.replace(day=1)
        spend = self._one(
            "SELECT COALESCE(SUM(cost_usd) FILTER (WHERE recorded_at >= :d), 0) AS today, "
            "COALESCE(SUM(cost_usd) FILTER (WHERE recorded_at >= :m), 0) AS month FROM cost_ledger",
            d=day, m=month,
        )
        return {
            "task_states": {c["state"]: c["n"] for c in counts},
            "spend": spend,
            "projects": self._all(
                "SELECT id, name, status FROM project WHERE status NOT IN ('completed', 'cancelled') "
                "ORDER BY created_at DESC LIMIT 10"
            ),
            "running": self.tasks(state="running", limit=20),
            "recent_events": self.events(limit=15),
        }

    # -- company ----------------------------------------------------------------
    def company(self) -> dict[str, Any]:
        departments = self._all(
            """
            SELECT d.key, d.name, d.goals, d.paused, d.manager_agent_id,
                   (SELECT count(*) FROM task t WHERE t.department = d.key
                      AND t.state NOT IN ('accepted','cancelled','failed')) AS open_tasks,
                   (SELECT count(*) FROM task t WHERE t.department = d.key AND t.state = 'accepted') AS accepted,
                   (SELECT count(*) FROM task t WHERE t.department = d.key AND t.kind = 'work'
                      AND t.state = 'accepted' AND t.revision_round = 0) AS first_pass,
                   (SELECT COALESCE(SUM(c.cost_usd), 0) FROM cost_ledger c JOIN run r ON r.id = c.run_id
                      JOIN job j ON j.id = r.job_id JOIN task t ON t.id = j.task_id
                      WHERE t.department = d.key) AS cost
            FROM department d ORDER BY d.created_at, d.key
            """
        )
        agents = self._all(
            """
            SELECT a.id, a.role, a.department, a.manager, v.id AS version_id, v.tier,
                   v.status AS version_status, v.requested_tools, v.instructions, v.created_at
            FROM agent a LEFT JOIN agent_version v ON v.agent_id = a.id AND v.status = 'active'
            ORDER BY a.department, a.role
            """
        )
        for dept in departments:
            accepted = dept["accepted"] or 0
            # business-rules §14: fewer than 10 tasks is insufficient data.
            dept["first_pass_rate"] = (
                None if accepted < 10 else round(dept["first_pass"] / accepted, 3)
            )
        return {"departments": departments, "agents": agents}

    # -- usage ------------------------------------------------------------------
    def usage(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        totals = self._one(
            """
            SELECT COALESCE(SUM(cost_usd), 0) AS month_cost,
                   COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,
                   COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens,
                   COALESCE(SUM(output_tokens), 0) AS output_tokens,
                   count(*) FILTER (WHERE error_code IS NOT NULL) AS errors,
                   count(*) AS calls
            FROM cost_ledger WHERE recorded_at >= :m
            """, m=month,
        )
        hits = int(totals["cache_hit_tokens"])
        misses = int(totals["cache_miss_tokens"])
        elapsed_days = max((now - month).total_seconds() / 86_400, 1 / 24)
        next_month = (month + timedelta(days=32)).replace(day=1)
        days_in_month = (next_month - month).days
        month_cost = Decimal(str(totals["month_cost"]))
        return {
            "month": totals | {
                "cache_hit_ratio": None if hits + misses == 0 else round(hits / (hits + misses), 4),
                # Labelled as an estimate in the UI (api-spec §3.6).
                "projected_month_cost_estimate": format(
                    (month_cost / Decimal(str(elapsed_days)) * days_in_month).quantize(Decimal("0.0001")), "f"),
            },
            "by_day": self._all(
                "SELECT date_trunc('day', recorded_at) AS day, COALESCE(SUM(cost_usd), 0) AS cost, "
                "count(*) AS calls FROM cost_ledger WHERE recorded_at >= :since "
                "GROUP BY 1 ORDER BY 1", since=now - timedelta(days=30),
            ),
            "by_tier": self._all(
                "SELECT m.tier, COALESCE(SUM(c.cost_usd), 0) AS cost, "
                "COALESCE(SUM(c.cache_hit_tokens + c.cache_miss_tokens), 0) AS input_tokens, "
                "COALESCE(SUM(c.output_tokens), 0) AS output_tokens FROM cost_ledger c "
                "LEFT JOIN model_registry m ON m.model_id = c.model_id WHERE c.recorded_at >= :m "
                "GROUP BY m.tier", m=month,
            ),
            "by_department": self._all(
                "SELECT t.department, COALESCE(SUM(c.cost_usd), 0) AS cost FROM cost_ledger c "
                "JOIN run r ON r.id = c.run_id JOIN job j ON j.id = r.job_id "
                "JOIN task t ON t.id = j.task_id WHERE c.recorded_at >= :m GROUP BY t.department",
                m=month,
            ),
            "by_project": self._all(
                "SELECT p.id, p.name, COALESCE(SUM(c.cost_usd), 0) AS cost FROM cost_ledger c "
                "JOIN run r ON r.id = c.run_id JOIN job j ON j.id = r.job_id "
                "JOIN task t ON t.id = j.task_id JOIN project p ON p.id = t.project_id "
                "WHERE c.recorded_at >= :m GROUP BY p.id, p.name", m=month,
            ),
        }

    def models(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT model_id, provider, provider_model_id, tier, capabilities, context_window, "
            "max_output_tokens, input_price_per_mtok, output_price_per_mtok, "
            "cache_read_price_per_mtok, enabled FROM model_registry ORDER BY tier, model_id"
        )

    # -- events, commands, system ----------------------------------------------
    def events(self, after: int | None = None, subject_like: str | None = None,
               limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = [], {"limit": limit}
        if after is not None:
            clauses.append("id > :after")
            params["after"] = after
        if subject_like:
            clauses.append("(subject LIKE :s OR payload::text LIKE :s)")
            params["s"] = subject_like
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ASC" if after is not None else "DESC"
        return self._all(
            f"SELECT id, type, subject, payload, created_at FROM event {where} "
            f"ORDER BY id {order} LIMIT :limit", **params,
        )

    def latest_event_id(self) -> int:
        return self._one("SELECT COALESCE(max(id), 0) AS id FROM event")["id"]

    def commands(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, type, project_id, payload, status, result, created_at, processed_at "
            "FROM command ORDER BY created_at DESC LIMIT :limit", limit=limit,
        )

    def system(self) -> dict[str, Any]:
        return {
            "workers": self._all(
                "SELECT id, hostname, state, last_heartbeat FROM worker "
                "WHERE state <> 'dead' AND last_heartbeat > now() - interval '10 minutes' "
                "ORDER BY last_heartbeat DESC"
            ),
            "jobs": {r["state"]: r["n"] for r in self._all(
                "SELECT state, count(*) AS n FROM job GROUP BY state")},
            "last_event_id": self.latest_event_id(),
        }

    def memory(self, status: str | None, limit: int = 200) -> list[dict[str, Any]]:
        clause = "WHERE status = :s" if status else ""
        return self._all(
            "SELECT id, kind, scope, scope_id, left(content, 2000) AS content, source, author, "
            f"status, reviewer, data_class, supersedes, created_at FROM memory_entry {clause} "
            "ORDER BY created_at DESC LIMIT :limit", s=status, limit=limit,
        )

    def plan_for_approval(self, approval_id: uuid.UUID) -> dict[str, Any] | None:
        return self._one(
            "SELECT p.id, p.status, p.project_id, pr.name AS project_name, p.task_graph->>'rendered' "
            "AS rendered FROM plan p JOIN project pr ON pr.id = p.project_id WHERE p.approval_id = :a",
            a=str(approval_id),
        )
