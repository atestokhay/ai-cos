"""The API's write paths (app role). The API records what the founder said —
a specification verbatim, an answer, a command — and nothing more: the
Orchestrator in the worker decides what follows (api-spec §1, §3.1)."""

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

from apps.api.security import ApiError
from core.foundation.ids import new_uuid7
from core.orchestrator.domain.planning import spec_hash

FOUNDER = "founder"


def _event(conn: Connection, type_: str, subject: str, payload: dict[str, Any]) -> None:
    conn.execute(
        text("INSERT INTO event (type, subject, payload) VALUES (:t, :s, CAST(:p AS jsonb))"),
        {"t": type_, "s": subject, "p": json.dumps(payload, default=str)},
    )


def _command(conn: Connection, type_: str, project_id: str | None, payload: dict[str, Any]) -> str:
    command_id = str(new_uuid7())
    conn.execute(
        text(
            "INSERT INTO command (id, type, project_id, payload) "
            "VALUES (:id, :t, :p, CAST(:payload AS jsonb))"
        ),
        {"id": command_id, "t": type_, "p": project_id, "payload": json.dumps(payload)},
    )
    _event(conn, "command.received", f"command:{command_id}", {"type": type_, "project_id": project_id})
    return command_id


def _spec_memory(conn: Connection, project_id: str, spec_id: str, number: int, spec_text: str) -> None:
    """The specification is the founder's own text: approved knowledge for the
    project's agents, superseding the previous version (business-rules §13)."""
    previous = conn.execute(
        text(
            "SELECT id FROM memory_entry WHERE kind = 'project_specification' "
            "AND scope = 'project' AND scope_id = :p AND status = 'approved' "
            "ORDER BY created_at DESC LIMIT 1"
        ),
        {"p": project_id},
    ).scalar_one_or_none()
    conn.execute(
        text(
            "INSERT INTO memory_entry (id, kind, scope, scope_id, content, source, author, "
            "status, reviewer, supersedes) VALUES (:id, 'project_specification', 'project', "
            ":p, :content, :source, 'founder', 'approved', 'founder', :sup)"
        ),
        {"id": str(new_uuid7()), "p": project_id, "content": spec_text,
         "source": f"spec_version:{spec_id}:v{number}", "sup": None if previous is None else str(previous)},
    )
    if previous is not None:
        conn.execute(
            text("UPDATE memory_entry SET status = 'superseded' WHERE id = :id"), {"id": str(previous)}
        )


def _insert_spec(conn: Connection, project_id: str, number: int, spec_text: str,
                 parent_id: str | None) -> dict[str, Any]:
    spec_id = str(new_uuid7())
    digest = spec_hash(spec_text)
    conn.execute(
        text(
            "INSERT INTO spec_version (id, project_id, number, text, hash, parent_version_id, author) "
            "VALUES (:id, :p, :n, :t, :h, :parent, 'founder')"
        ),
        {"id": spec_id, "p": project_id, "n": number, "t": spec_text, "h": digest, "parent": parent_id},
    )
    _spec_memory(conn, project_id, spec_id, number, spec_text)
    _event(conn, "spec.versioned", f"project:{project_id}", {"number": number, "hash": digest})
    return {"id": spec_id, "number": number, "hash": digest}


def _latest_spec(conn: Connection, project_id: str) -> Any:
    # spec_version is insert-only (no role may lock its rows); the project row
    # lock serialises version numbering per project.
    conn.execute(text("SELECT 1 FROM project WHERE id = :p FOR UPDATE"), {"p": project_id})
    row = conn.execute(
        text("SELECT id, number, text FROM spec_version WHERE project_id = :p "
             "ORDER BY number DESC LIMIT 1"),
        {"p": project_id},
    ).one_or_none()
    if row is None:
        raise ApiError(404, "not_found", "project not found")
    return row


class CommandStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def new_project(self, name: str, business_line: str, specification: str) -> dict[str, Any]:
        project_id = str(new_uuid7())
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO project (id, name, business_line, owner) "
                         "VALUES (:id, :n, :b, 'founder')"),
                    {"id": project_id, "n": name.strip(), "b": business_line.strip()},
                )
                spec = _insert_spec(conn, project_id, 1, specification, None)
                command_id = _command(conn, "new_project", project_id, {"spec_version_id": spec["id"]})
                _event(conn, "project.created", f"project:{project_id}", {"name": name.strip()})
        except IntegrityError as exc:
            raise ApiError(409, "conflict", "a project with this name already exists") from exc
        return {"project_id": project_id, "spec_version": spec, "command_id": command_id}

    def amend(self, project_id: uuid.UUID, specification: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            status = conn.execute(
                text("SELECT status FROM project WHERE id = :p"), {"p": str(project_id)}
            ).scalar_one_or_none()
            if status is None:
                raise ApiError(404, "not_found", "project not found")
            if status == "cancelled":
                raise ApiError(409, "conflict", "the project is cancelled")
            latest = _latest_spec(conn, str(project_id))
            spec = _insert_spec(conn, str(project_id), latest.number + 1, specification, str(latest.id))
            command_id = _command(conn, "amend_project", str(project_id), {"spec_version_id": spec["id"]})
        return {"project_id": str(project_id), "spec_version": spec, "command_id": command_id}

    def answer_clarification(self, clarification_id: uuid.UUID, answer: str) -> dict[str, Any]:
        """The answer becomes a new SpecVersion (business-rules §2 rule 6): the
        previous text verbatim, followed by the question and the answer."""
        with self._engine.begin() as conn:
            row = conn.execute(
                text("SELECT id, project_id, question, answer FROM clarification "
                     "WHERE id = :id FOR UPDATE"),
                {"id": str(clarification_id)},
            ).one_or_none()
            if row is None:
                raise ApiError(404, "not_found", "clarification not found")
            if row.answer is not None:
                raise ApiError(409, "conflict", "this clarification is already answered")
            project_id = str(row.project_id)
            latest = _latest_spec(conn, project_id)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            amended = (
                f"{latest.text}\n\n---\nClarification answered by the founder on {stamp}\n"
                f"Q: {row.question}\nA: {answer}\n"
            )
            spec = _insert_spec(conn, project_id, latest.number + 1, amended, str(latest.id))
            conn.execute(
                text("UPDATE clarification SET answer = :a, answered_at = now(), "
                     "resulting_spec_version_id = :s WHERE id = :id"),
                {"id": str(clarification_id), "a": answer, "s": spec["id"]},
            )
            command_id = _command(conn, "answer_clarification", project_id,
                                  {"clarification_id": str(clarification_id),
                                   "spec_version_id": spec["id"]})
        return {"project_id": project_id, "spec_version": spec, "command_id": command_id}

    def question(self, question: str, project_id: uuid.UUID | None) -> dict[str, Any]:
        with self._engine.begin() as conn:
            if project_id is not None and conn.execute(
                text("SELECT 1 FROM project WHERE id = :p"), {"p": str(project_id)}
            ).one_or_none() is None:
                raise ApiError(404, "not_found", "project not found")
            command_id = _command(conn, "question", None if project_id is None else str(project_id),
                                  {"text": question})
        return {"command_id": command_id}

    def control(self, payload: dict[str, Any], project_id: str | None = None) -> dict[str, Any]:
        with self._engine.begin() as conn:
            command_id = _command(conn, "control", project_id, payload)
        return {"command_id": command_id}

    def task_for_plan_approval(self, approval_id: uuid.UUID) -> str | None:
        """The analysis task behind a plan approval, for attaching the founder's
        rejection reason as a note."""
        with self._engine.connect() as conn:
            return conn.execute(
                text("SELECT j.task_id FROM plan p JOIN job j ON j.id = p.job_id "
                     "WHERE p.approval_id = :a"),
                {"a": str(approval_id)},
            ).scalar_one_or_none()
