import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class StepOutcome:
    """What executing a step produced, before it is recorded."""

    result: dict | None = None
    usage: dict | None = None
    redacted_result_ref: str | None = None


@dataclass(frozen=True)
class StoredStep:
    """A committed step found for the same job, sequence and request hash."""

    id: uuid.UUID
    run_id: uuid.UUID
    sequence: int
    result: dict | None
