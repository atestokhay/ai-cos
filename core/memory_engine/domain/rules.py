"""Memory rules. Pure."""

from core.memory_engine.domain.entities import (
    DataClass,
    MemoryEntry,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
    RetrievalScope,
)


class MemoryRuleError(ValueError):
    pass


# A lesson can be promoted only if it cites AI-COS's own evidence (§13).
_EVIDENCE_PREFIXES = ("evidence:", "record:", "task:")


def check_new_entry(entry: MemoryEntry) -> None:
    if not entry.source.strip():
        raise MemoryRuleError("a memory entry needs a source")
    if (entry.scope is MemoryScope.COMPANY) != (entry.scope_id is None):
        raise MemoryRuleError("company scope has no scope id; other scopes need one")
    if entry.kind is MemoryKind.LESSON and not entry.source.startswith(_EVIDENCE_PREFIXES):
        raise MemoryRuleError("a lesson must cite AI-COS evidence (evidence:, record: or task:)")
    if entry.kind is MemoryKind.AGENT_WORKING_CONTEXT and entry.status is not MemoryStatus.UNREVIEWED:
        raise MemoryRuleError("agent working notes are stored unreviewed")
    if entry.kind is MemoryKind.COMPANY_POLICY:
        # business-rules §13 / architecture §9: approved by the founder through Git.
        raise MemoryRuleError("company policy is managed in Git, not through memory")


def retrievable(entry: MemoryEntry, who: RetrievalScope) -> bool:
    """Retrieve, do not inject: only approved entries in the caller's scope,
    plus the caller's own unreviewed working notes in the same project."""
    if entry.data_class is DataClass.RESTRICTED:
        return False  # never sent to a provider (architecture §5.1)
    in_scope = (
        entry.scope is MemoryScope.COMPANY
        or (entry.scope is MemoryScope.DEPARTMENT and entry.scope_id == who.department)
        or (entry.scope is MemoryScope.PROJECT and entry.scope_id == who.project_id)
    )
    if not in_scope:
        return False
    if entry.status is MemoryStatus.APPROVED:
        return True
    return (
        entry.status is MemoryStatus.UNREVIEWED
        and entry.author == who.agent_id
        and entry.scope is MemoryScope.PROJECT
    )


def review_transition(current: MemoryStatus, decision: MemoryStatus) -> MemoryStatus:
    """Founder or independent reviewer decision. No automatic promotion."""
    allowed = {
        MemoryStatus.DRAFT: {MemoryStatus.PROPOSED, MemoryStatus.REJECTED},
        MemoryStatus.PROPOSED: {MemoryStatus.APPROVED, MemoryStatus.REJECTED},
        MemoryStatus.UNREVIEWED: {MemoryStatus.APPROVED, MemoryStatus.REJECTED},
        MemoryStatus.APPROVED: {MemoryStatus.EXPIRED},
    }
    if decision not in allowed.get(current, set()):
        raise MemoryRuleError(f"memory entry cannot go from {current.value} to {decision.value}")
    return decision
