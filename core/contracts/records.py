"""Typed records exchanged about a task, and evidence kinds (data-model §4).

A record's payload is validated against the schema of its kind before it is
stored. The payload schemas here are minimal: the documents name the record
kinds but do not define their fields yet.
"""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class RecordKind(StrEnum):
    TASK_ASSIGNMENT = "task_assignment"
    REPORT = "report"
    BLOCKED = "blocked"
    REVIEW_REQUEST = "review_request"
    REVIEW_RESULT = "review_result"
    ESCALATION = "escalation"
    PROPOSAL = "proposal"


class RecordStatus(StrEnum):
    RECORDED = "recorded"  # stored; no effect on task state
    APPLIED = "applied"  # caused a task transition
    REJECTED = "rejected"  # broke a rule; stored as a trace, no effect


class ReviewDecision(StrEnum):
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"


class EvidenceKind(StrEnum):
    TEST = "test"
    BUILD = "build"
    CI_RUN = "ci_run"
    DIFF = "diff"
    REVIEW = "review"
    ARTIFACT = "artifact"


class _Payload(BaseModel):
    # Unknown fields are rejected: a payload cannot smuggle extra instructions,
    # and in particular cannot carry a task state.
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReportPayload(_Payload):
    summary: str = Field(min_length=1)


class BlockedPayload(_Payload):
    reason: str = Field(min_length=1)


class ReviewRequestPayload(_Payload):
    pass


class ReviewResultPayload(_Payload):
    decision: ReviewDecision
    comments: str = ""


_SCHEMAS: dict[RecordKind, type[_Payload]] = {
    RecordKind.REPORT: ReportPayload,
    RecordKind.BLOCKED: BlockedPayload,
    RecordKind.REVIEW_REQUEST: ReviewRequestPayload,
    RecordKind.REVIEW_RESULT: ReviewResultPayload,
}


def validate_payload(kind: RecordKind, payload: dict[str, Any]) -> dict[str, Any]:
    """Return the validated payload as plain JSON data.

    Raises ValueError for an invalid payload or a kind with no schema yet
    (TaskAssignment, Escalation, Proposal belong to later groups).
    """
    schema = _SCHEMAS.get(kind)
    if schema is None:
        raise ValueError(f"record kind '{kind.value}' has no payload schema yet")
    return schema.model_validate(payload).model_dump(mode="json")
