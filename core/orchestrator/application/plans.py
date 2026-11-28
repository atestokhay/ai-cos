"""Plan approval: open the founder's L3 approval for each proposed plan, and
act on the founder's decision. The decision itself is made only in the
gateway, with a passkey; this code reads it and consumes it."""

import logging
from typing import Any

from core.contracts.records import RecordKind, ReviewDecision
from core.orchestrator.application.ports import (
    ApprovalGatewayPort,
    ApprovalNotConsumableError,
    EventPort,
    ProjectStorePort,
)
from core.orchestrator.domain.entities import FOUNDER, Plan, PlanStatus, ProjectStatus
from core.orchestrator.domain.planning import plan_approval_payload
from core.workflow_engine.application.records import SubmitRecord
from core.workflow_engine.domain.exceptions import WorkflowError
from core.workflow_engine.domain.states import TaskState

_log = logging.getLogger(__name__)

APPROVE_PLAN_TOOL = "approve_plan"
# A plan waits for the founder for up to three days per approval request; an
# expired request is reopened with the same payload.
PLAN_APPROVAL_MINUTES = 3 * 24 * 60


class ResolvePlans:
    def __init__(
        self,
        *,
        projects: ProjectStorePort,
        approvals: ApprovalGatewayPort,
        submit_record: SubmitRecord,
        events: EventPort,
    ) -> None:
        self._projects = projects
        self._approvals = approvals
        self._submit_record = submit_record
        self._events = events

    def execute(self) -> int:
        changed = 0
        for plan in self._projects.plans_in_status(PlanStatus.PROPOSED):
            changed += self._open(plan)
        for plan in self._projects.plans_in_status(PlanStatus.AWAITING_APPROVAL):
            changed += self._resolve(plan)
        for plan in self._projects.applied_plans_with_analysis_in_review():
            changed += self._accept_analysis(plan)
        return changed

    def payload(self, plan: Plan) -> dict[str, Any]:
        project = self._projects.get_project(plan.project_id)
        spec = self._projects.get_spec(plan.spec_version_id)
        return plan_approval_payload(
            plan_id=str(plan.id),
            project_id=str(plan.project_id),
            project_name=project.name if project else "",
            spec_version_id=str(plan.spec_version_id),
            spec_version_hash=spec.hash if spec else "",
            task_graph=plan.task_graph,
            budget_envelope=plan.budget_envelope,
        )

    def _open(self, plan: Plan) -> int:
        orchestrator = self._projects.orchestrator_agent_id()
        state = self._approvals.open(
            APPROVE_PLAN_TOOL, self.payload(plan), str(orchestrator), PLAN_APPROVAL_MINUTES
        )
        if self._projects.set_plan_approval(plan.id, state.approval_id):
            self._events.emit(
                "approval.requested", f"plan:{plan.id}",
                {"approval_id": str(state.approval_id), "project_id": str(plan.project_id)},
            )
            return 1
        return 0

    def _resolve(self, plan: Plan) -> int:
        state = None if plan.approval_id is None else self._approvals.state(plan.approval_id)
        if state is None or state.status == "expired":
            return self._open(plan)
        if state.status == "approved":
            try:
                self._approvals.consume(plan.approval_id, self.payload(plan))
            except ApprovalNotConsumableError as exc:
                _log.error("orchestrator.plan_approval_not_consumable plan_id=%s error=%s", plan.id, exc)
                return 0
            return self._apply(plan)
        if state.status == "consumed":
            return self._apply(plan)  # consumed earlier; the apply did not finish
        if state.status == "rejected":
            return self._reject(plan)
        return 0  # pending

    def _apply(self, plan: Plan) -> int:
        orchestrator = self._projects.orchestrator_agent_id()
        applied = self._projects.apply_plan(plan, orchestrator)
        if applied is None:
            return 0
        self._events.emit(
            "plan.applied", f"project:{plan.project_id}",
            {"plan_id": str(plan.id), "tasks": len(applied)},
        )
        _log.info("orchestrator.plan_applied plan_id=%s tasks=%s", plan.id, len(applied))
        self._accept_analysis(plan)
        return 1

    def _analysis_review(self, plan: Plan, decision: ReviewDecision, comments: str) -> bool:
        task = self._projects.analysis_task_for_plan(plan)
        if task is None or task.state is not TaskState.IN_REVIEW:
            return False
        try:
            self._submit_record.execute(
                task.id, RecordKind.REVIEW_RESULT,
                {"decision": decision.value, "comments": comments}, sender=FOUNDER,
            )
        except WorkflowError as exc:
            _log.error("orchestrator.analysis_review_failed task_id=%s error=%s", task.id, exc)
            return False
        return True

    def _accept_analysis(self, plan: Plan) -> int:
        return int(self._analysis_review(
            plan, ReviewDecision.APPROVED,
            f"Plan approved by the founder with a passkey (approval {plan.approval_id}).",
        ))

    def _reject(self, plan: Plan) -> int:
        if not self._projects.set_plan_status(plan.id, PlanStatus.AWAITING_APPROVAL, PlanStatus.REJECTED):
            return 0
        task = self._projects.analysis_task_for_plan(plan)
        note = None if task is None else self._projects.last_founder_note(task.id)
        self._analysis_review(
            plan, ReviewDecision.CHANGES_REQUESTED,
            note or "The founder rejected the plan without a comment.",
        )
        self._projects.set_project_status(plan.project_id, ProjectStatus.ANALYSIS)
        self._events.emit("plan.rejected", f"project:{plan.project_id}", {"plan_id": str(plan.id)})
        return 1
