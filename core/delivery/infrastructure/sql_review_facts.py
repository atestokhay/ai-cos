"""ReviewFactsPort from the Workflow Engine's records (app role)."""

import uuid

from sqlalchemy import Engine, text

from core.delivery.domain.delivery import ReviewFacts


class SqlReviewFacts:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def facts_for(self, task_id: uuid.UUID) -> ReviewFacts:
        with self._engine.connect() as conn:
            state = conn.execute(text("SELECT state FROM task WHERE id = :t"),
                                 {"t": str(task_id)}).scalar_one_or_none()
            reviewer = conn.execute(
                text("SELECT sender FROM record WHERE task_id = :t AND kind = 'review_result' "
                     "AND status = 'applied' AND payload->>'decision' = 'approved' "
                     "ORDER BY created_at DESC LIMIT 1"),
                {"t": str(task_id)},
            ).scalar_one_or_none()
            authors = conn.execute(
                text("SELECT DISTINCT sender FROM record WHERE task_id = :t AND kind = 'report' "
                     "AND status <> 'rejected'"),
                {"t": str(task_id)},
            ).scalars().all()
        return ReviewFacts(task_accepted=state == "accepted", reviewer=reviewer,
                           authors=frozenset(authors))
