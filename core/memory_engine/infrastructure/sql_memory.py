"""memory_entry with PostgreSQL full-text search (migration 0040). The worker
role inserts and reads; the app role also reviews."""

import uuid
from datetime import timezone

from sqlalchemy import Engine, text

from core.memory_engine.domain.entities import (
    DataClass,
    MemoryEntry,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
)

_COLUMNS = (
    "id, kind, scope, scope_id, content, source, author, status, data_class, "
    "reviewer, supersedes, created_at"
)


def _entry(row) -> MemoryEntry:
    created = row.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return MemoryEntry(
        id=uuid.UUID(str(row.id)),
        kind=MemoryKind(row.kind),
        scope=MemoryScope(row.scope),
        scope_id=row.scope_id,
        content=row.content,
        source=row.source,
        author=row.author,
        status=MemoryStatus(row.status),
        data_class=DataClass(row.data_class),
        reviewer=row.reviewer,
        supersedes=None if row.supersedes is None else uuid.UUID(str(row.supersedes)),
        created_at=created,
    )


class SqlMemoryStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def add(self, entry: MemoryEntry) -> bool:
        with self._engine.begin() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM memory_entry WHERE kind = :kind AND source = :source LIMIT 1"),
                {"kind": entry.kind.value, "source": entry.source},
            ).one_or_none()
            if exists is not None:
                return False
            conn.execute(
                text(
                    "INSERT INTO memory_entry (id, kind, scope, scope_id, content, source, "
                    "author, status, data_class, supersedes) VALUES (:id, :kind, :scope, "
                    ":scope_id, :content, :source, :author, :status, :data_class, :supersedes)"
                ),
                {
                    "id": str(entry.id),
                    "kind": entry.kind.value,
                    "scope": entry.scope.value,
                    "scope_id": entry.scope_id,
                    "content": entry.content,
                    "source": entry.source,
                    "author": entry.author,
                    "status": entry.status.value,
                    "data_class": entry.data_class.value,
                    "supersedes": None if entry.supersedes is None else str(entry.supersedes),
                },
            )
        return True

    def get(self, entry_id: uuid.UUID) -> MemoryEntry | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(f"SELECT {_COLUMNS} FROM memory_entry WHERE id = :id"),
                {"id": str(entry_id)},
            ).one_or_none()
        return None if row is None else _entry(row)

    def search(
        self, query: str, scopes: list[tuple[MemoryScope, str | None]], limit: int
    ) -> list[MemoryEntry]:
        conditions = []
        params: dict = {"q": query or "", "limit": limit}
        for i, (scope, scope_id) in enumerate(scopes):
            if scope_id is None:
                conditions.append(f"(scope = :s{i} AND scope_id IS NULL)")
            else:
                conditions.append(f"(scope = :s{i} AND scope_id = :sid{i})")
                params[f"sid{i}"] = scope_id
            params[f"s{i}"] = scope.value
        if not conditions:
            return []
        where = " OR ".join(conditions)
        # Rank by full-text match; entries that do not match still follow,
        # newest first, so a short query does not hide the specification.
        sql = (
            f"SELECT {_COLUMNS}, ts_rank(search, plainto_tsquery('simple', :q)) AS rank "
            f"FROM memory_entry WHERE ({where}) "
            "AND status NOT IN ('rejected', 'superseded', 'expired') "
            "ORDER BY rank DESC, created_at DESC LIMIT :limit"
        )
        with self._engine.connect() as conn:
            rows = conn.execute(text(sql), params).all()
        return [_entry(r) for r in rows]

    def set_status(
        self, entry_id: uuid.UUID, expected: MemoryStatus, new: MemoryStatus, reviewer: str
    ) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "UPDATE memory_entry SET status = :new, reviewer = :reviewer, "
                    "last_verified_at = now() WHERE id = :id AND status = :expected"
                ),
                {"id": str(entry_id), "new": new.value, "expected": expected.value,
                 "reviewer": reviewer},
            )
        return result.rowcount == 1

    def supersede(self, entry_id: uuid.UUID) -> None:
        # The worker role has no UPDATE on memory_entry; superseding happens
        # when the founder (app role) records the replacement.
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE memory_entry SET status = 'superseded' "
                    "WHERE id = :id AND status = 'approved'"
                ),
                {"id": str(entry_id)},
            )

    def list(
        self, status: str | None = None, scope: str | None = None,
        scope_id: str | None = None, limit: int = 100,
    ) -> list[MemoryEntry]:
        clauses, params = [], {"limit": limit}
        if status:
            clauses.append("status = :status")
            params["status"] = status
        if scope:
            clauses.append("scope = :scope")
            params["scope"] = scope
        if scope_id:
            clauses.append("scope_id = :scope_id")
            params["scope_id"] = scope_id
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(f"SELECT {_COLUMNS} FROM memory_entry {where} "
                     "ORDER BY created_at DESC LIMIT :limit"),
                params,
            ).all()
        return [_entry(r) for r in rows]
