"""Read-only SQL for the read_task_history tool. Uses the `app` role's engine,
which has SELECT on record, evidence, run and job (and nothing more on them)."""

import uuid
from typing import Any

from sqlalchemy import Engine, text

from core.tool_registry.domain.tools import RunBinding


def _as_uuid(value: object) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


class SqlLiveRunResolver:
    """Binds a tool call to a lease.

    A run id alone proves nothing: run ids are not secret and outlive their
    runs. The run must be the current run of a job that is running right now,
    leased by the named worker, with an unexpired lease and the same fencing
    generation, i.e. exactly the conditions under which that worker's own
    writes would still be accepted (see task_queue fencing guards).
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def resolve(self, run_id: uuid.UUID, worker_id: uuid.UUID) -> RunBinding | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT j.task_id, j.pinned_agent_version
                    FROM run r
                    JOIN job j ON j.id = r.job_id
                    WHERE r.id = :run_id
                      AND r.state = 'running'
                      AND r.worker_id = :worker_id
                      AND j.state = 'running'
                      AND j.worker_id = :worker_id
                      AND r.fencing_generation = j.fencing_generation
                      AND j.lease_expiry > now()
                    """
                ),
                {"run_id": str(run_id), "worker_id": str(worker_id)},
            ).one_or_none()
        if row is None:
            return None
        return RunBinding(
            task_id=_as_uuid(row.task_id),
            pinned_agent_version=(
                None if row.pinned_agent_version is None else _as_uuid(row.pinned_agent_version)
            ),
        )


class SqlTaskHistoryReader:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def read(self, task_id: uuid.UUID, limit: int) -> dict[str, Any]:
        params = {"task_id": str(task_id), "limit": limit}
        with self._engine.connect() as conn:
            records = conn.execute(
                text(
                    "SELECT kind, payload, sender, receiver, status, created_at "
                    "FROM record WHERE task_id = :task_id "
                    "ORDER BY created_at DESC, id DESC LIMIT :limit"
                ),
                params,
            ).all()
            evidence = conn.execute(
                text(
                    "SELECT kind, source, exit_code, reference, hash, created_at "
                    "FROM evidence WHERE task_id = :task_id "
                    "ORDER BY created_at DESC, id DESC LIMIT :limit"
                ),
                params,
            ).all()
        return {
            "task_id": str(task_id),
            "records": [
                {
                    "kind": r.kind,
                    "payload": r.payload,
                    "sender": r.sender,
                    "receiver": r.receiver,
                    "status": r.status,
                    "created_at": r.created_at.isoformat(),
                }
                for r in records
            ],
            "evidence": [
                {
                    "kind": e.kind,
                    "source": e.source,
                    "exit_code": e.exit_code,
                    "reference": e.reference,
                    "hash": e.hash,
                    "created_at": e.created_at.isoformat(),
                }
                for e in evidence
            ],
        }
