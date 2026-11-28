"""GovernanceService: the GovernancePort the gateway enforces before every call."""

from core.contracts.governance import (
    ActionContext,
    BudgetCheckRequest,
    BudgetVerdict,
    PermissionLevel,
    EmergencyStateDTO,
    GovernanceVerdict,
)
from core.governance.application.check_budget import CheckBudget
from core.governance.application.issue_verdict import IssueVerdict
from core.governance.application.ports import EmergencyStatePort


class GovernanceService:
    def __init__(
        self,
        issue_verdict: IssueVerdict,
        emergency: EmergencyStatePort,
        check_budget: CheckBudget,
    ) -> None:
        self._issue_verdict = issue_verdict
        self._emergency = emergency
        self._check_budget = check_budget

    def admit(self, ctx: ActionContext) -> GovernanceVerdict:
        return self._issue_verdict.execute(ctx)

    def emergency_state(self) -> EmergencyStateDTO | None:
        state = self._emergency.current()
        if state is None:
            return None
        return EmergencyStateDTO(level=state.level, scope=state.scope)

    def check_budget(self, request: BudgetCheckRequest) -> BudgetVerdict:
        return self._check_budget.execute(request)

    def granted_tools(self) -> dict[str, PermissionLevel]:
        return self._issue_verdict.granted_tools()
