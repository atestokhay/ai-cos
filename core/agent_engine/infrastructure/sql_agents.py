"""Read-only agent definitions. Works with the worker or the app role."""

import uuid

from sqlalchemy import Engine, text

from core.agent_engine.domain.entities import (
    Agent,
    AgentTier,
    AgentVersion,
    AgentVersionStatus,
)


def _as_uuid(value: object) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


class SqlAgentStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def get_agent(self, agent_id: uuid.UUID) -> Agent | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT id, role, department, manager FROM agent WHERE id = :id"),
                {"id": str(agent_id)},
            ).one_or_none()
        if row is None:
            return None
        return Agent(
            id=_as_uuid(row.id), role=row.role, department=row.department, manager=row.manager
        )

    def get_version(self, version_id: uuid.UUID) -> AgentVersion | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT id, agent_id, instructions, playbook_references, "
                    "requested_tools, tier, status, golden_task_result "
                    "FROM agent_version WHERE id = :id"
                ),
                {"id": str(version_id)},
            ).one_or_none()
        if row is None:
            return None
        return AgentVersion(
            id=_as_uuid(row.id),
            agent_id=_as_uuid(row.agent_id),
            instructions=row.instructions,
            playbook_references=tuple(row.playbook_references or ()),
            requested_tools=frozenset(row.requested_tools or ()),
            tier=AgentTier(row.tier),
            status=AgentVersionStatus(row.status),
            golden_task_result=row.golden_task_result,
        )

    def active_version_for(self, agent_id: uuid.UUID) -> uuid.UUID | None:
        with self._engine.connect() as conn:
            version_id = conn.execute(
                text(
                    "SELECT id FROM agent_version "
                    "WHERE agent_id = :agent_id AND status = 'active'"
                ),
                {"agent_id": str(agent_id)},
            ).scalar_one_or_none()
        return None if version_id is None else _as_uuid(version_id)
