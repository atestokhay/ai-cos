"""Task state machine, record schemas and workflow rules. Pure; no I/O."""

import uuid

import pytest

from core.contracts.records import RecordKind, ReviewDecision, validate_payload
from core.task_queue.domain.states import JobState
from core.workflow_engine.domain.entities import TaskRequirement
from core.workflow_engine.domain.exceptions import (
    IndependentReviewError,
    InvalidTransitionError,
    MissingEvidenceError,
)
from core.workflow_engine.domain.rules import (
    MAX_REVISION_ROUNDS,
    decide_review,
    job_idempotency_key,
    task_state_for_job,
)
from core.workflow_engine.domain.states import TaskState, is_terminal, task_transition

S = TaskState

ALLOWED = {
    S.PROPOSED: {S.READY, S.CANCELLED},
    S.READY: {S.RUNNING, S.CANCELLED},
    S.RUNNING: {S.IN_REVIEW, S.BLOCKED, S.FAILED, S.CANCELLED},
    S.IN_REVIEW: {S.ACCEPTED, S.REVISION, S.BLOCKED, S.FAILED},
    S.ACCEPTED: set(),
    S.BLOCKED: {S.READY, S.CANCELLED},
    S.REVISION: {S.READY, S.CANCELLED},
    S.FAILED: {S.READY},
    S.CANCELLED: set(),
}


class TestTaskTransitions:
    @pytest.mark.parametrize("current", list(S))
    @pytest.mark.parametrize("requested", list(S))
    def test_exactly_the_documented_edges_are_allowed(self, current, requested):
        if requested in ALLOWED[current]:
            assert task_transition(current, requested) is requested
        else:
            with pytest.raises(InvalidTransitionError):
                task_transition(current, requested)

    def test_main_flow(self):
        state = S.PROPOSED
        for nxt in (S.READY, S.RUNNING, S.IN_REVIEW, S.ACCEPTED):
            state = task_transition(state, nxt)
        assert state is S.ACCEPTED

    def test_revision_returns_to_the_ready_flow(self):
        assert task_transition(S.REVISION, S.READY) is S.READY

    def test_proposed_cannot_skip_ready(self):
        with pytest.raises(InvalidTransitionError) as exc_info:
            task_transition(S.PROPOSED, S.RUNNING)
        assert "proposed" in str(exc_info.value) and "running" in str(exc_info.value)

    def test_running_cannot_be_accepted_without_review(self):
        with pytest.raises(InvalidTransitionError):
            task_transition(S.RUNNING, S.ACCEPTED)

    @pytest.mark.parametrize("state", [S.ACCEPTED, S.FAILED, S.CANCELLED])
    def test_terminal_states(self, state):
        assert is_terminal(state)

    @pytest.mark.parametrize(
        "state", [S.PROPOSED, S.READY, S.RUNNING, S.IN_REVIEW, S.BLOCKED, S.REVISION]
    )
    def test_non_terminal_states(self, state):
        assert not is_terminal(state)


class TestTaskRequirement:
    def test_construction(self):
        task_id, requirement_id = uuid.uuid4(), uuid.uuid4()
        req = TaskRequirement(task_id=task_id, requirement_id=requirement_id)
        assert (req.task_id, req.requirement_id) == (task_id, requirement_id)


class TestJobMapping:
    def test_key_contains_task_and_round(self):
        task_id = uuid.uuid4()
        assert job_idempotency_key(task_id, 0) == f"task:{task_id}:round:0"
        assert job_idempotency_key(task_id, 0) != job_idempotency_key(task_id, 1)

    @pytest.mark.parametrize(
        ("job_state", "task_state"),
        [
            (JobState.SUCCEEDED, S.IN_REVIEW),
            (JobState.FAILED, S.FAILED),
            (JobState.DEAD, S.FAILED),
            (JobState.CANCELLED, S.CANCELLED),
            (JobState.QUEUED, None),
            (JobState.LEASED, None),
            (JobState.RUNNING, None),
        ],
    )
    def test_task_state_for_job(self, job_state, task_state):
        assert task_state_for_job(job_state) is task_state

    def test_every_job_outcome_is_a_legal_task_transition(self):
        for job_state in JobState:
            target = task_state_for_job(job_state)
            if target is not None:
                task_transition(S.RUNNING, target)


def _review(**overrides):
    args = dict(
        task_state=S.IN_REVIEW,
        revision_round=0,
        reviewer="reviewer-1",
        authors=frozenset({"author-1"}),
        has_evidence=True,
        decision=ReviewDecision.APPROVED,
    )
    return decide_review(**{**args, **overrides})


class TestDecideReview:
    def test_independent_approval_with_evidence_accepts(self):
        outcome = _review()
        assert (outcome.next_state, outcome.error) == (S.ACCEPTED, None)

    def test_reviewer_cannot_be_the_author(self):
        outcome = _review(reviewer="author-1")
        assert isinstance(outcome.error, IndependentReviewError)
        assert outcome.next_state is None

    def test_reviewer_cannot_be_any_of_several_authors(self):
        outcome = _review(reviewer="author-2", authors=frozenset({"author-1", "author-2"}))
        assert isinstance(outcome.error, IndependentReviewError)

    def test_author_cannot_request_changes_on_own_work_either(self):
        outcome = _review(reviewer="author-1", decision=ReviewDecision.CHANGES_REQUESTED)
        assert isinstance(outcome.error, IndependentReviewError)

    def test_unknown_author_cannot_be_shown_independent(self):
        outcome = _review(authors=frozenset())
        assert isinstance(outcome.error, IndependentReviewError)

    def test_approval_without_evidence_is_rejected(self):
        outcome = _review(has_evidence=False)
        assert isinstance(outcome.error, MissingEvidenceError)

    def test_changes_requested_does_not_need_evidence(self):
        outcome = _review(has_evidence=False, decision=ReviewDecision.CHANGES_REQUESTED)
        assert (outcome.next_state, outcome.revision_round) == (S.REVISION, 1)

    @pytest.mark.parametrize("state", [s for s in S if s is not S.IN_REVIEW])
    def test_only_a_task_in_review_can_be_reviewed(self, state):
        assert isinstance(_review(task_state=state).error, InvalidTransitionError)

    def test_two_revision_rounds_then_blocked(self):
        assert MAX_REVISION_ROUNDS == 2
        changes = ReviewDecision.CHANGES_REQUESTED
        first = _review(revision_round=0, decision=changes)
        second = _review(revision_round=1, decision=changes)
        third = _review(revision_round=2, decision=changes)
        assert (first.next_state, first.revision_round, first.escalate) == (S.REVISION, 1, False)
        assert (second.next_state, second.revision_round, second.escalate) == (S.REVISION, 2, False)
        assert (third.next_state, third.revision_round, third.escalate) == (S.BLOCKED, 2, True)

    def test_approval_is_still_possible_after_two_rounds(self):
        assert _review(revision_round=2).next_state is S.ACCEPTED

    def test_every_outcome_is_a_legal_transition(self):
        for decision in ReviewDecision:
            for rounds in range(3):
                outcome = _review(revision_round=rounds, decision=decision)
                task_transition(S.IN_REVIEW, outcome.next_state)


class TestRecordPayloads:
    def test_valid_payloads(self):
        assert validate_payload(RecordKind.REPORT, {"summary": "done"}) == {
            "summary": "done",
            "deliverable": "",
        }
        assert validate_payload(RecordKind.BLOCKED, {"reason": "no access"}) == {
            "reason": "no access"
        }
        assert validate_payload(RecordKind.REVIEW_REQUEST, {}) == {}
        assert validate_payload(RecordKind.REVIEW_RESULT, {"decision": "approved"}) == {
            "decision": "approved",
            "comments": "",
        }

    @pytest.mark.parametrize(
        ("kind", "payload"),
        [
            (RecordKind.REPORT, {}),
            (RecordKind.REPORT, {"summary": ""}),
            (RecordKind.BLOCKED, {"reason": ""}),
            (RecordKind.REVIEW_RESULT, {"decision": "accepted"}),
            (RecordKind.REVIEW_RESULT, {}),
        ],
    )
    def test_invalid_payloads(self, kind, payload):
        with pytest.raises(ValueError):
            validate_payload(kind, payload)

    @pytest.mark.parametrize(
        "kind", [RecordKind.REPORT, RecordKind.BLOCKED, RecordKind.REVIEW_RESULT]
    )
    def test_a_payload_cannot_carry_a_task_state(self, kind):
        base = {
            RecordKind.REPORT: {"summary": "done"},
            RecordKind.BLOCKED: {"reason": "x"},
            RecordKind.REVIEW_RESULT: {"decision": "approved"},
        }[kind]
        with pytest.raises(ValueError):
            validate_payload(kind, {**base, "state": "accepted"})

    def test_proposal_has_no_schema_yet(self):
        with pytest.raises(ValueError, match="no payload schema"):
            validate_payload(RecordKind.PROPOSAL, {})

    def test_assignment_escalation_and_note_payloads(self):
        assert validate_payload(
            RecordKind.TASK_ASSIGNMENT,
            {"assignee": "a", "plan_id": "p", "requirement_ids": ["r"]},
        ) == {"assignee": "a", "plan_id": "p", "requirement_ids": ["r"]}
        with pytest.raises(ValueError):
            validate_payload(
                RecordKind.TASK_ASSIGNMENT, {"assignee": "a", "plan_id": "p", "requirement_ids": []}
            )
        assert validate_payload(RecordKind.ESCALATION, {"reason": "x"}) == {"reason": "x"}
        assert validate_payload(RecordKind.NOTE, {"text": "x"}) == {"text": "x"}
