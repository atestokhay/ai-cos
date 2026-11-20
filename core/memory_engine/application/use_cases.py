import logging
import uuid

from core.foundation.ids import new_uuid7
from core.memory_engine.application.ports import MemoryStorePort
from core.memory_engine.domain.entities import (
    DataClass,
    MemoryEntry,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
    RetrievalScope,
)
from core.memory_engine.domain.rules import (
    MemoryRuleError,
    check_new_entry,
    retrievable,
    review_transition,
)

_log = logging.getLogger(__name__)


class RecordMemory:
    def __init__(self, store: MemoryStorePort) -> None:
        self._store = store

    def execute(
        self,
        *,
        kind: MemoryKind,
        scope: MemoryScope,
        scope_id: str | None,
        content: str,
        source: str,
        author: str,
        status: MemoryStatus,
        data_class: DataClass = DataClass.PROJECT_CONFIDENTIAL,
        supersedes: uuid.UUID | None = None,
    ) -> MemoryEntry | None:
        """Store an entry; None if the same kind and source is already stored."""
        entry = MemoryEntry(
            id=new_uuid7(),
            kind=kind,
            scope=scope,
            scope_id=scope_id,
            content=content.strip(),
            source=source,
            author=author,
            status=status,
            data_class=data_class,
            supersedes=supersedes,
        )
        check_new_entry(entry)
        if not entry.content:
            raise MemoryRuleError("a memory entry needs content")
        if not self._store.add(entry):
            return None
        if supersedes is not None:
            # A conflicting record names what it replaces (§13).
            self._store.supersede(supersedes)
        return entry


class ReviewMemory:
    def __init__(self, store: MemoryStorePort) -> None:
        self._store = store

    def execute(self, entry_id: uuid.UUID, decision: MemoryStatus, reviewer: str) -> MemoryEntry:
        entry = self._store.get(entry_id)
        if entry is None:
            raise MemoryRuleError(f"memory entry {entry_id} does not exist")
        if entry.author == reviewer:
            raise MemoryRuleError("an entry cannot be reviewed by its author")
        new = review_transition(entry.status, decision)
        if not self._store.set_status(entry_id, entry.status, new, reviewer):
            raise MemoryRuleError(f"memory entry {entry_id} changed concurrently")
        _log.info("memory.reviewed entry_id=%s status=%s", entry_id, new.value)
        return self._store.get(entry_id)


class RetrieveContext:
    """A bounded, task-relevant context pack (architecture §9)."""

    def __init__(self, store: MemoryStorePort) -> None:
        self._store = store

    def execute(
        self, query: str, who: RetrievalScope, limit: int = 8, max_chars: int = 6_000
    ) -> list[MemoryEntry]:
        scopes: list[tuple[MemoryScope, str | None]] = [
            (MemoryScope.COMPANY, None),
            (MemoryScope.DEPARTMENT, who.department),
        ]
        if who.project_id:
            scopes.append((MemoryScope.PROJECT, who.project_id))
        candidates = self._store.search(query, scopes, limit * 3)
        kept: list[MemoryEntry] = []
        used = 0
        for entry in candidates:
            if not retrievable(entry, who):
                continue
            if used + len(entry.content) > max_chars:
                continue
            kept.append(entry)
            used += len(entry.content)
            if len(kept) >= limit:
                break
        return kept
