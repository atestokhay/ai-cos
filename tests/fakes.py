"""Test doubles shared by unit tests."""

from core.contracts.governance import (
    ActionContext,
    BudgetCheckRequest,
    BudgetVerdict,
    Decision,
    EmergencyStateDTO,
    GovernanceVerdict,
    PermissionLevel,
)


class AllowAllGovernance:
    """A GovernancePort that admits everything, for tests of other concerns.

    Production code has no equivalent: the gateway always wires the real
    GovernanceService.
    """

    def emergency_state(self) -> EmergencyStateDTO | None:
        return None

    def admit(self, ctx: ActionContext) -> GovernanceVerdict:
        return GovernanceVerdict(
            decision=Decision.ALLOW,
            permission_level=PermissionLevel.L0,
            reason="test: allow all",
            approval_required=False,
        )

    def check_budget(self, request: BudgetCheckRequest) -> BudgetVerdict:
        return BudgetVerdict(allowed=True)

    def granted_tools(self) -> dict[str, PermissionLevel]:
        return {"model_call": PermissionLevel.L0}
