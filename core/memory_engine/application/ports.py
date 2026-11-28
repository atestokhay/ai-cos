import uuid
from typing import Protocol

from core.memory_engine.domain.entities import MemoryEntry, MemoryScope, MemoryStatus


class MemoryStorePort(Protocol):
    def add(self, entry: MemoryEntry) -> bool:
        """False if an entry with the same kind and source already exists."""
        ...

    def get(self, entry_id: uuid.UUID) -> MemoryEntry | None: ...

    def search(
        self, query: str, scopes: list[tuple[MemoryScope, str | None]], limit: int
    ) -> list[MemoryEntry]:
        """Entries in any of the scopes, best full-text match first (most
        recent first when the query matches nothing)."""
        ...

    def set_status(
        self, entry_id: uuid.UUID, expected: MemoryStatus, new: MemoryStatus, reviewer: str
    ) -> bool: ...

    def supersede(self, entry_id: uuid.UUID) -> None: ...
