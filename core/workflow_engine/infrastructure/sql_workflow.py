"""PostgreSQL adapters for the workflow engine.

Task state, records and evidence are written with the `worker` role's engine.
Dependencies are created with the `app` role's engine (it creates tasks).
No role can UPDATE or DELETE a record or evidence row.
"""

import json
import uuid
from collections.abc import Sequence

from sqlalchemy import Connection, Engine, bindparam, text

from core.contracts.records import RecordKind, RecordStatus
from core.workflow_engine.domain.entities import Evidence, Record, Task, TaskKind
from core.workflow_engine.domain.states import TaskState

_TASK_COLUMNS = (
    "id, project_id, department, state, acceptance_criteria, revision_round, "
    "owner_agent_id, deadline, budget_envelope, parent_task_id, title, kind, "
    "dispatch_seq, plan_id"
)


def _as_uuid(value: object) -> uuid.UUID | None:
    if value is None or isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _task(row) -> Task:
    return Task(
        id=_as_uuid(row.id),
        project_id=_as_uuid(row.project_id),
        department=row.department,
        state=TaskState(row.state),
        acceptance_criteria=row.acceptance_criteria,
        revision_round=row.revision_round,
        owner_agent_id=_as_uuid(row.owner_agent_id),
        deadline=row.deadline,
        budget_envelope=row.budget_envelope,
        parent_task_id=_as_uuid(row.parent_task_id),
        title=row.title,
        kind=TaskKind(row.kind),
        dispatch_seq=row.dispatch_seq,
        plan_id=_as_uuid(row.plan_id),
    )


def emit_event(conn: Connection, type_: str, subject: str, payload: dict) -> None:
    """Append to the event feed in the caller's transaction (data-model §4)."""
    conn.execute(
        text("INSERT INTO event (type, subject, payload) VALUES (:t, :s, CAST(:p AS jsonb))"),
        {"t": type_, "s": subject, "p": json.dumps(payload, default=str)},
    )


def _transition(
    conn: Connection,
    task_id: uuid.UUID,
    expected: TaskState,
    new: TaskState,
    revision_round: int | None,
    bump_dispatch: bool = False,
) -> bool:
    row = conn.execute(
        text(
            """
            UPDATE task
            SET state = :new,
                revision_round = COALESCE(CAST(:revision_round AS integer), revision_round),
                dispatch_seq = dispatch_seq + CASE WHEN :bump THEN 1 ELSE 0 END
            WHERE id = :id AND state = :expected
            RETURNING project_id, kind, department, title
            """
        ),
        {
            "id": str(task_id),
            "expected": expected.value,
            "new": new.value,
            "revision_round": revision_round,
            "bump": bump_dispatch,
        },
    ).one_or_none()
    if row is None:
        return False
    # Same transaction as the state change.
    emit_event(
        conn,
        "task.state_changed",
        f"task:{task_id}",
        {
            "from": expected.value,
            "to": new.value,
            "project_id": row.project_id,
            "kind": row.kind,
            "department": row.department,
            "title": row.title,
        },
    )
    return True


class SqlTaskStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def get(self, task_id: uuid.UUID) -> Task | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(f"SELECT {_TASK_COLUMNS} FROM task WHERE id = :id"),
                {"id": str(task_id)},
            ).one_or_none()
        return None if row is None else _task(row)

    def list_in_states(self, states: Sequence[TaskState]) -> list[Task]:
        statement = text(
            f"SELECT {_TASK_COLUMNS} FROM task WHERE state IN :states "
            "ORDER BY created_at, id"
        ).bindparams(bindparam("states", expanding=True))
        with self._engine.connect() as conn:
            rows = conn.execute(statement, {"states": [s.value for s in states]}).all()
        return [_task(row) for row in rows]

    def transition(
        self,
        task_id: uuid.UUID,
        expected: TaskState,
        new: TaskState,
        revision_round: int | None = None,
    ) -> bool:
        with self._engine.begin() as conn:
            return _transition(conn, task_id, expected, new, revision_round)

    def release(self, task_id: uuid.UUID, expected: TaskState) -> bool:
        with self._engine.begin() as conn:
            return _transition(conn, task_id, expected, TaskState.READY, None, bump_dispatch=True)

    def unaccepted_dependencies(self, task_id: uuid.UUID) -> list[uuid.UUID]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT d.depends_on_task_id
                    FROM task_dependency d
                    JOIN task t ON t.id = d.depends_on_task_id
                    WHERE d.task_id = :id AND t.state <> 'accepted'
                    ORDER BY d.depends_on_task_id
                    """
                ),
                {"id": str(task_id)},
            ).scalars()
            return [_as_uuid(value) for value in rows]


class SqlDependencyStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def add(self, task_id: uuid.UUID, depends_on_task_id: uuid.UUID) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO task_dependency (task_id, depends_on_task_id) "
                    "VALUES (:task_id, :depends_on) "
                    "ON CONFLICT (task_id, depends_on_task_id) DO NOTHING"
                ),
                {"task_id": str(task_id), "depends_on": str(depends_on_task_id)},
            )

    def would_create_cycle(
        self, task_id: uuid.UUID, depends_on_task_id: uuid.UUID
    ) -> bool:
        """True if depends_on_task_id already depends, directly or not, on task_id."""
        with self._engine.connect() as conn:
            found = conn.execute(
                text(
                    """
                    WITH RECURSIVE upstream AS (
                        SELECT depends_on_task_id AS id
                        FROM task_dependency WHERE task_id = :start
                        UNION
                        SELECT d.depends_on_task_id
                        FROM task_dependency d JOIN upstream u ON d.task_id = u.id
                    )
                    SELECT 1 FROM upstream WHERE id = :target LIMIT 1
                    """
                ),
                {"start": str(depends_on_task_id), "target": str(task_id)},
            ).one_or_none()
        return found is not None


def _insert_record(conn: Connection, record: Record) -> None:
    conn.execute(
        text(
            """
            INSERT INTO record (id, task_id, run_id, kind, payload, sender, receiver, status)
            VALUES (:id, :task_id, :run_id, :kind, CAST(:payload AS jsonb),
                    :sender, :receiver, :status)
            """
        ),
        {
            "id": str(record.id),
            "task_id": str(record.task_id),
            "run_id": str(record.run_id) if record.run_id else None,
            "kind": record.kind.value,
            "payload": json.dumps(record.payload),
            "sender": record.sender,
            "receiver": record.receiver,
            "status": record.status.value,
        },
    )


class SqlRecordStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def append(self, record: Record) -> None:
        with self._engine.begin() as conn:
            _insert_record(conn, record)

    def append_with_transition(
        self,
        record: Record,
        expected: TaskState,
        new: TaskState,
        revision_round: int | None = None,
    ) -> bool:
        with self._engine.begin() as conn:
            if not _transition(conn, record.task_id, expected, new, revision_round):
                return False
            _insert_record(conn, record)
            return True

    def authors(self, task_id: uuid.UUID) -> frozenset[str]:
        with self._engine.connect() as conn:
            senders = conn.execute(
                text(
                    "SELECT DISTINCT sender FROM record "
                    "WHERE task_id = :id AND kind = 'report' AND status <> 'rejected'"
                ),
                {"id": str(task_id)},
            ).scalars()
            return frozenset(senders)

    def list_for_task(self, task_id: uuid.UUID) -> list[Record]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, task_id, run_id, kind, payload, sender, receiver, status "
                    "FROM record WHERE task_id = :id AND status <> 'rejected' "
                    "ORDER BY created_at, id"
                ),
                {"id": str(task_id)},
            ).all()
        return [
            Record(
                id=_as_uuid(row.id),
                task_id=_as_uuid(row.task_id),
                run_id=_as_uuid(row.run_id),
                kind=RecordKind(row.kind),
                payload=row.payload,
                sender=row.sender,
                receiver=row.receiver,
                status=RecordStatus(row.status),
            )
            for row in rows
        ]

    def exists_for_job(self, job_id: uuid.UUID, kind: RecordKind) -> bool:
        with self._engine.connect() as conn:
            found = conn.execute(
                text(
                    """
                    SELECT 1 FROM record rec
                    JOIN run ON run.id = rec.run_id
                    WHERE run.job_id = :job_id
                      AND rec.kind = :kind
                      AND rec.status <> 'rejected'
                    LIMIT 1
                    """
                ),
                {"job_id": str(job_id), "kind": kind.value},
            ).one_or_none()
        return found is not None


class SqlEvidenceStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def add(self, evidence: Evidence) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO evidence (id, task_id, kind, source, exit_code, reference, hash)
                    VALUES (:id, :task_id, :kind, :source, :exit_code, :reference, :hash)
                    """
                ),
                {
                    "id": str(evidence.id),
                    "task_id": str(evidence.task_id),
                    "kind": evidence.kind.value,
                    "source": evidence.source,
                    "exit_code": evidence.exit_code,
                    "reference": evidence.reference,
                    "hash": evidence.hash,
                },
            )

    def exists_for(self, task_id: uuid.UUID) -> bool:
        with self._engine.connect() as conn:
            found = conn.execute(
                text("SELECT 1 FROM evidence WHERE task_id = :id LIMIT 1"),
                {"id": str(task_id)},
            ).one_or_none()
        return found is not None
