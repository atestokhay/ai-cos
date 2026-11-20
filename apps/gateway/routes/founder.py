"""Founder governance routes. Called by the API on the founder's behalf with the
founder's own session token in X-Founder-Session; no service secret."""

import uuid

from fastapi import APIRouter, Header, HTTPException, Query, Request

from core.contracts.approvals import (
    ApprovalView,
    BudgetCapChange,
    BudgetCapCommit,
    BudgetView,
    EmergencyStopRequest,
    EmergencyView,
    StepUpAssertion,
    StepUpOptions,
)

router = APIRouter(prefix="/founder", tags=["founder"])


def _founder(request: Request, token: str | None):
    services = request.app.state.founder
    services.require_founder(token)
    return services


@router.get("/approvals", response_model=list[ApprovalView])
def list_approvals(
    request: Request,
    status: list[str] | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    x_founder_session: str | None = Header(default=None),
) -> list[ApprovalView]:
    return _founder(request, x_founder_session).list_approvals(status, limit)


@router.get("/approvals/{approval_id}", response_model=ApprovalView)
def get_approval(
    approval_id: uuid.UUID, request: Request, x_founder_session: str | None = Header(default=None)
) -> ApprovalView:
    view = _founder(request, x_founder_session).get_approval(approval_id)
    if view is None:
        raise HTTPException(status_code=404, detail="approval not found")
    return view


@router.post("/approvals/{approval_id}/step-up", response_model=StepUpOptions)
def approval_step_up(
    approval_id: uuid.UUID, request: Request, x_founder_session: str | None = Header(default=None)
) -> StepUpOptions:
    return _founder(request, x_founder_session).approval_step_up(approval_id)


@router.post("/approvals/{approval_id}/approve", response_model=ApprovalView)
def approve(
    approval_id: uuid.UUID,
    body: StepUpAssertion,
    request: Request,
    x_founder_session: str | None = Header(default=None),
) -> ApprovalView:
    return _founder(request, x_founder_session).approve(
        approval_id, body.challenge_id, body.credential
    )


@router.post("/approvals/{approval_id}/reject", response_model=ApprovalView)
def reject(
    approval_id: uuid.UUID, request: Request, x_founder_session: str | None = Header(default=None)
) -> ApprovalView:
    return _founder(request, x_founder_session).reject(approval_id)


@router.get("/budgets", response_model=list[BudgetView])
def budgets(request: Request, x_founder_session: str | None = Header(default=None)) -> list[BudgetView]:
    return _founder(request, x_founder_session).list_budgets()


@router.post("/budgets/step-up", response_model=StepUpOptions)
def budget_step_up(
    body: BudgetCapChange, request: Request, x_founder_session: str | None = Header(default=None)
) -> StepUpOptions:
    return _founder(request, x_founder_session).budget_step_up(body)


@router.put("/budgets", response_model=list[BudgetView])
def set_budget(
    body: BudgetCapCommit, request: Request, x_founder_session: str | None = Header(default=None)
) -> list[BudgetView]:
    services = _founder(request, x_founder_session)
    change = BudgetCapChange(scope=body.scope, scope_id=body.scope_id, cap=body.cap)
    services.set_budget_cap(change, body.challenge_id, body.credential)
    return services.list_budgets()


@router.get("/emergency", response_model=EmergencyView)
def emergency(request: Request, x_founder_session: str | None = Header(default=None)) -> EmergencyView:
    return _founder(request, x_founder_session).emergency_view()


@router.post("/emergency/stop", response_model=EmergencyView)
def stop(
    body: EmergencyStopRequest, request: Request, x_founder_session: str | None = Header(default=None)
) -> EmergencyView:
    return _founder(request, x_founder_session).stop(body)


@router.post("/emergency/resume/step-up", response_model=StepUpOptions)
def resume_step_up(request: Request, x_founder_session: str | None = Header(default=None)) -> StepUpOptions:
    return _founder(request, x_founder_session).resume_step_up()


@router.post("/emergency/resume", response_model=EmergencyView)
def resume(
    body: StepUpAssertion, request: Request, x_founder_session: str | None = Header(default=None)
) -> EmergencyView:
    return _founder(request, x_founder_session).resume(body.challenge_id, body.credential)


@router.get("/audit")
def audit(
    request: Request,
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=100, ge=1, le=500),
    x_founder_session: str | None = Header(default=None),
) -> list[dict]:
    return _founder(request, x_founder_session).reader.audit_entries(limit, q)


@router.get("/audit/verify")
def audit_verify(request: Request, x_founder_session: str | None = Header(default=None)) -> dict:
    return _founder(request, x_founder_session).reader.verify_audit_chain()


@router.get("/verdicts")
def verdicts(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    x_founder_session: str | None = Header(default=None),
) -> list[dict]:
    return _founder(request, x_founder_session).reader.verdicts(limit)


@router.get("/policy")
def policy(request: Request, x_founder_session: str | None = Header(default=None)) -> dict:
    return _founder(request, x_founder_session).policy_view()


@router.get("/providers")
def providers(request: Request, x_founder_session: str | None = Header(default=None)) -> list[dict]:
    return _founder(request, x_founder_session).providers.provider_status()


@router.get("/push/public-key")
def push_public_key(request: Request, x_founder_session: str | None = Header(default=None)) -> dict:
    _founder(request, x_founder_session)
    push = request.app.state.push
    return {"public_key": None if push is None else push.public_key}


@router.post("/push/test")
def push_test(request: Request, x_founder_session: str | None = Header(default=None)) -> dict:
    _founder(request, x_founder_session)
    push = request.app.state.push
    if push is None or push.sender is None:
        return {"configured": False, "delivered": 0}
    return {"configured": True, "delivered": push.send_test()}


@router.get("/credentials")
def credentials(request: Request, x_founder_session: str | None = Header(default=None)) -> list[dict]:
    """Connected company and product accounts: kinds, scopes and which fields
    are present. Never a secret value."""
    _founder(request, x_founder_session)
    vault = request.app.state.credentials
    return [] if vault is None else vault.describe()
