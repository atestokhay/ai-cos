"""Governance admission shared by every action the gateway performs.

Order: EmergencyState → Policy → Approval. Model calls add a budget step
afterwards (pipeline); tool calls add the agent definition's requested-tools
check (tools). Nothing reaches a provider or a tool handler without passing here.
"""

from apps.gateway.adapters.base import GovernanceDeniedError
from core.contracts.governance import ActionContext, Decision, GovernanceVerdict
from core.governance.application.ports import GovernancePort


def admit_action(governance: GovernancePort, ctx: ActionContext) -> GovernanceVerdict:
    """Raise GovernanceDeniedError unless the action is admitted. Never retried."""
    # 1. Emergency-state check.
    emergency = governance.emergency_state()
    if emergency is not None:
        # Company-wide stop halts everything; department/agent scopes are
        # checked against future context — for now any active state blocks.
        raise GovernanceDeniedError(
            f"emergency stop active: level={emergency.level} scope={emergency.scope}"
        )

    # 2. Policy admission. Writes a verdict, allowed or denied.
    verdict = governance.admit(ctx)
    if verdict.decision == Decision.DENY:
        raise GovernanceDeniedError(f"governance denied {ctx.tool}: {verdict.reason}")

    # 3. Approval. No caller can present an approval reference yet, so a verdict
    # that requires one cannot be satisfied: silence is not approval.
    if verdict.approval_required:
        raise GovernanceDeniedError(
            f"{ctx.tool} requires founder approval and none can be presented"
        )
    return verdict
