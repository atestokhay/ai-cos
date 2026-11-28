"""Pure rules added for the V1 application."""

import json
import uuid
from decimal import Decimal

import pytest

from apps.api.security import RateLimiter, RateRule
from core.identity.domain.challenges import (
    approval_subject,
    budget_subject,
    derive_step_up_challenge,
)
from core.identity.domain.tokens import (
    csrf_matches,
    csrf_token_for,
    hash_token,
    new_recovery_code,
    normalize_recovery_code,
)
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
from core.orchestrator.domain.planning import (
    AnalysisValidationError,
    anchor_quote,
    parse_analysis,
    plan_approval_payload,
)
from core.workflow_engine.domain.entities import TaskKind
from core.workflow_engine.domain.rules import (
    PLAN_JOB_TYPE,
    TASK_JOB_TYPE,
    job_idempotency_key,
    job_type_for,
    review_idempotency_key,
)

SPEC = "Build a booking page. It must work on phones."


def _analysis(**overrides) -> str:
    data = {
        "requirements": [{"key": "R1", "text": "Booking page", "quote": "Build a booking page."}],
        "clarifications": [],
        "brief": {"goal": "g", "in_scope": [], "out_of_scope": [], "constraints": []},
        "tasks": [{"key": "T1", "title": "Copy", "department": "marketing",
                   "acceptance_criteria": "c", "requirements": ["R1"], "depends_on": []}],
        "estimates": {"budget_usd": None, "notes": ""},
    }
    data.update(overrides)
    return json.dumps(data)


class TestAnalysis:
    def test_verbatim_quote_is_anchored(self):
        analysis = parse_analysis(_analysis(), SPEC)
        assert analysis.requirements[0].anchor == 0
        assert not analysis.requirements[0].is_assumption

    def test_unquoted_requirement_is_an_assumption(self):
        reqs = [{"key": "R1", "text": "Dark mode", "quote": "dark mode"}]
        analysis = parse_analysis(_analysis(requirements=reqs), SPEC)
        assert analysis.requirements[0].is_assumption and analysis.requirements[0].quote is None

    def test_quote_must_be_exact(self):
        assert anchor_quote(SPEC, "build a booking page") is None
        assert anchor_quote(SPEC, "  It must work on phones.  ") == SPEC.index("It must")

    @pytest.mark.parametrize("tasks", [
        [{"key": "T1", "title": "x", "department": "marketing", "acceptance_criteria": "c",
          "requirements": ["R9"], "depends_on": []}],
        [{"key": "T1", "title": "x", "department": "legal", "acceptance_criteria": "c",
          "requirements": ["R1"], "depends_on": []}],
        [{"key": "T1", "title": "x", "department": "marketing", "acceptance_criteria": "c",
          "requirements": [], "depends_on": []}],
        [{"key": "T1", "title": "a", "department": "business", "acceptance_criteria": "c",
          "requirements": ["R1"], "depends_on": ["T2"]},
         {"key": "T2", "title": "b", "department": "business", "acceptance_criteria": "c",
          "requirements": ["R1"], "depends_on": ["T1"]}],
        [],
    ])
    def test_invalid_plans_are_refused(self, tasks):
        with pytest.raises(AnalysisValidationError):
            parse_analysis(_analysis(tasks=tasks), SPEC)

    def test_blocking_question_drops_the_tasks(self):
        analysis = parse_analysis(
            _analysis(clarifications=[{"question": "Which city?", "blocking": True}]), SPEC
        )
        assert analysis.blocking and analysis.tasks == ()

    def test_extra_fields_and_prose_are_refused(self):
        with pytest.raises(AnalysisValidationError):
            parse_analysis(_analysis(state="accepted"), SPEC)
        with pytest.raises(AnalysisValidationError):
            parse_analysis("Here is the plan.", SPEC)

    def test_approval_payload_is_deterministic(self):
        kwargs = dict(plan_id="p", project_id="q", project_name="n", spec_version_id="s",
                      spec_version_hash="h", task_graph={"tasks": [], "rendered": "x"},
                      budget_envelope=Decimal("2.50000000"))
        payload = plan_approval_payload(**kwargs)
        assert payload == plan_approval_payload(**kwargs)
        assert payload["budget_envelope"] == "2.50000000" and "rendered" not in payload


class TestStepUpBinding:
    def test_challenge_depends_on_subject_and_nonce(self):
        a = approval_subject(uuid.UUID(int=1), "hash-a")
        b = approval_subject(uuid.UUID(int=1), "hash-b")
        assert derive_step_up_challenge(a, b"n") != derive_step_up_challenge(b, b"n")
        assert derive_step_up_challenge(a, b"n") != derive_step_up_challenge(a, b"m")

    def test_budget_subject_binds_the_cap(self):
        assert budget_subject("month", "global", Decimal("100")) == budget_subject(
            "month", "global", Decimal("100.00"))
        assert budget_subject("month", "global", Decimal("100")) != budget_subject(
            "month", "global", Decimal("1000"))


class TestTokens:
    def test_csrf_is_bound_to_the_session(self):
        assert csrf_matches("token", csrf_token_for("token"))
        assert not csrf_matches("token", csrf_token_for("other"))
        assert not csrf_matches("token", None)

    def test_recovery_codes_normalise(self):
        code = new_recovery_code()
        assert normalize_recovery_code(code.lower().replace("-", " ")) == code
        assert hash_token(code) != code


def _entry(**overrides) -> MemoryEntry:
    values = dict(id=uuid.uuid4(), kind=MemoryKind.DEPARTMENT_KNOWLEDGE, scope=MemoryScope.DEPARTMENT,
                  scope_id="marketing", content="c", source="doc", author="founder",
                  status=MemoryStatus.APPROVED)
    values.update(overrides)
    return MemoryEntry(**values)


class TestMemoryRules:
    WHO = RetrievalScope(agent_id="agent-1", department="marketing", project_id="p1")

    def test_only_approved_in_scope_entries_are_retrieved(self):
        assert retrievable(_entry(), self.WHO)
        assert not retrievable(_entry(scope_id="business"), self.WHO)
        assert not retrievable(_entry(status=MemoryStatus.PROPOSED), self.WHO)
        assert not retrievable(_entry(data_class=DataClass.RESTRICTED), self.WHO)

    def test_own_working_notes_only_for_the_author(self):
        note = _entry(kind=MemoryKind.AGENT_WORKING_CONTEXT, scope=MemoryScope.PROJECT,
                      scope_id="p1", status=MemoryStatus.UNREVIEWED, author="agent-1")
        assert retrievable(note, self.WHO)
        assert not retrievable(note, RetrievalScope("agent-2", "marketing", "p1"))

    def test_lessons_need_evidence_and_policy_lives_in_git(self):
        with pytest.raises(MemoryRuleError):
            check_new_entry(_entry(kind=MemoryKind.LESSON, source="https://blog"))
        check_new_entry(_entry(kind=MemoryKind.LESSON, source="evidence:123"))
        with pytest.raises(MemoryRuleError):
            check_new_entry(_entry(kind=MemoryKind.COMPANY_POLICY, scope=MemoryScope.COMPANY, scope_id=None))

    def test_no_automatic_promotion_path(self):
        with pytest.raises(MemoryRuleError):
            review_transition(MemoryStatus.REJECTED, MemoryStatus.APPROVED)
        assert review_transition(MemoryStatus.PROPOSED, MemoryStatus.APPROVED) is MemoryStatus.APPROVED


class TestJobKeys:
    def test_release_gets_a_new_job_key(self):
        task_id = uuid.UUID(int=7)
        assert job_idempotency_key(task_id, 0) == f"task:{task_id}:round:0"
        assert job_idempotency_key(task_id, 0, 1) != job_idempotency_key(task_id, 0)
        assert review_idempotency_key(task_id, 1).startswith("review:")

    def test_job_type_by_kind(self):
        assert job_type_for(TaskKind.ANALYSIS) == PLAN_JOB_TYPE
        assert job_type_for(TaskKind.WORK) == TASK_JOB_TYPE == job_type_for(TaskKind.QUESTION)


class TestRateLimiter:
    def test_limit_then_retry_after(self):
        limiter = RateLimiter({"auth": RateRule(2, 60)})
        assert limiter.check("c", "auth") is None
        assert limiter.check("c", "auth") is None
        assert limiter.check("c", "auth") > 0
        assert limiter.check("other", "auth") is None
