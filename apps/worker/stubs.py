"""Stand-ins for the agents that produce records. No agent logic.

TODO(agent-engine): real reports and reviews come from agent runs.
"""

import uuid

from core.contracts.records import RecordKind, ReviewDecision
from core.workflow_engine.application.records import SubmitRecord
from core.workflow_engine.domain.entities import Record

STUB_AUTHOR_ID = "stub-author"


class StubReporter:
    """Writes the Report an authoring agent would write after its run."""

    def __init__(self, submit_record: SubmitRecord, author_id: str = STUB_AUTHOR_ID) -> None:
        self._submit_record = submit_record
        self._author_id = author_id

    def report(self, task_id: uuid.UUID, run_id: uuid.UUID | None = None) -> Record:
        return self._submit_record.execute(
            task_id,
            RecordKind.REPORT,
            {"summary": "simulated run completed"},
            sender=self._author_id,
            run_id=run_id,
        )


class StubReviewer:
    """Writes a ReviewResult under a given reviewer identity."""

    def __init__(self, submit_record: SubmitRecord, reviewer_id: str) -> None:
        self._submit_record = submit_record
        self._reviewer_id = reviewer_id

    def review(
        self, task_id: uuid.UUID, decision: ReviewDecision, comments: str = ""
    ) -> Record:
        return self._submit_record.execute(
            task_id,
            RecordKind.REVIEW_RESULT,
            {"decision": decision.value, "comments": comments},
            sender=self._reviewer_id,
        )
