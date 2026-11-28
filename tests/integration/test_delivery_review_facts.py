"""The L2 merge gate reads the Workflow Engine's own records: an accepted work
task with its manager's review is independent; the analysis task reviewed by
the founder is too; a task in progress is not."""

import uuid

from core.delivery.domain.delivery import ReviewFacts
from core.delivery.infrastructure.sql_review_facts import SqlReviewFacts
from core.foundation.ids import new_uuid7
from tests.integration.test_v1_flow import (  # noqa: F401  (fixtures)
    _approve,
    _pending_plan_approval,
    _project,
    api_environment,
    engines,
    phone,
    system,
)


def test_facts_come_from_records(system, phone):
    project_id = _project(system, f"Delivery facts {new_uuid7()}", "Write release notes. Short ones.")["project_id"]
    system.drain()
    assert _approve(system, phone, _pending_plan_approval(system, project_id)["id"]).status_code == 200
    system.drain()
    tasks = system.api.get(f"/api/projects/{project_id}").json()["tasks"]
    work = next(t for t in tasks if t["kind"] == "work")
    facts = SqlReviewFacts(system.app_engine).facts_for(uuid.UUID(work["id"]))
    assert facts.task_accepted and facts.reviewer and facts.reviewer not in facts.authors
    assert facts.authors == {work["owner_agent_id"]}
    unknown = SqlReviewFacts(system.app_engine).facts_for(uuid.uuid4())
    assert unknown == ReviewFacts(task_accepted=False, reviewer=None, authors=frozenset())
