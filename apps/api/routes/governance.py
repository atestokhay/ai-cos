"""Approvals, budgets, emergency stop, audit and policy. The decisions are made
in the gateway, which holds the governance identity and verifies the founder's
passkey itself; these routes forward the founder's request and session."""

import uuid

from fastapi import APIRouter, Depends, Query, Request

from apps.api.security import ApiError, require_founder, session_token
from core.contracts.api import ApprovalRejection
from core.contracts.approvals import (
    BudgetCapChange,
    BudgetCapCommit,
    EmergencyStopRequest,
    StepUpAssertion,
)

router = APIRouter(prefix="/api", tags=["governance"], dependencies=[Depends(require_founder)])


def _gw(request: Request, method: str, path: str, **kwargs):
    return request.app.state.gateway.request(method, path, session_token(request) or "", **kwargs)


@router.get("/approvals")
def approvals(request: Request, status: list[str] | None = Query(default=None)) -> list[dict]:
    items = _gw(request, "GET", "/approvals", params={"status": status} if status else None)
    read = request.app.state.read_models
    for item in items:
        if item.get("tool") == "approve_plan":
            plan = read.plan_for_approval(uuid.UUID(item["id"]))
            item["plan"] = None if plan is None else {k: plan[k] for k in ("id", "status", "project_name")}
    return items


@router.get("/approvals/{approval_id}")
def approval(approval_id: uuid.UUID, request: Request) -> dict:
    item = _gw(request, "GET", f"/approvals/{approval_id}")
    if item.get("tool") == "approve_plan":
        item["plan"] = request.app.state.read_models.plan_for_approval(approval_id)
    return item


@router.post("/approvals/{approval_id}/step-up")
def approval_step_up(approval_id: uuid.UUID, request: Request) -> dict:
    return _gw(request, "POST", f"/approvals/{approval_id}/step-up")


@router.post("/approvals/{approval_id}/approve")
def approve(approval_id: uuid.UUID, body: StepUpAssertion, request: Request) -> dict:
    return _gw(request, "POST", f"/approvals/{approval_id}/approve", json=body.model_dump(mode="json"))


@router.post("/approvals/{approval_id}/reject")
def reject(approval_id: uuid.UUID, body: ApprovalRejection, request: Request) -> dict:
    if body.reason.strip():
        # The reason reaches the next analysis as the founder's note.
        task_id = request.app.state.commands.task_for_plan_approval(approval_id)
        if task_id is not None:
            request.app.state.commands.control(
                {"target_type": "task", "target_id": str(task_id), "action": "note",
                 "text": body.reason.strip()}
            )
    return _gw(request, "POST", f"/approvals/{approval_id}/reject")


@router.get("/budgets")
def budgets(request: Request) -> list[dict]:
    return _gw(request, "GET", "/budgets")


@router.post("/budgets/step-up")
def budget_step_up(body: BudgetCapChange, request: Request) -> dict:
    return _gw(request, "POST", "/budgets/step-up", json=body.model_dump(mode="json"))


@router.put("/budgets")
def set_budget(body: BudgetCapCommit, request: Request) -> list[dict]:
    return _gw(request, "PUT", "/budgets", json=body.model_dump(mode="json"))


@router.get("/emergency")
def emergency(request: Request) -> dict:
    return _gw(request, "GET", "/emergency")


@router.post("/emergency/stop")
def stop(body: EmergencyStopRequest, request: Request) -> dict:
    return _gw(request, "POST", "/emergency/stop", json=body.model_dump(mode="json"))


@router.post("/emergency/resume/step-up")
def resume_step_up(request: Request) -> dict:
    return _gw(request, "POST", "/emergency/resume/step-up")


@router.post("/emergency/resume")
def resume(body: StepUpAssertion, request: Request) -> dict:
    return _gw(request, "POST", "/emergency/resume", json=body.model_dump(mode="json"))


@router.get("/audit")
def audit(request: Request, q: str | None = Query(default=None, max_length=200),
          limit: int = Query(default=100, ge=1, le=500)) -> list[dict]:
    return _gw(request, "GET", "/audit", params={"q": q, "limit": limit} if q else {"limit": limit})


@router.get("/audit/verify")
def audit_verify(request: Request) -> dict:
    return _gw(request, "GET", "/audit/verify")


@router.get("/verdicts")
def verdicts(request: Request, limit: int = Query(default=100, ge=1, le=500)) -> list[dict]:
    return _gw(request, "GET", "/verdicts", params={"limit": limit})


@router.get("/policy")
def policy(request: Request) -> dict:
    """Tools the policy grants, with each agent's requested tools beside them.
    Policy changes go through Git (business-rules §9.4); this is read-only."""
    policy = _gw(request, "GET", "/policy")
    agents = request.app.state.read_models.company()["agents"]
    policy["agents"] = [
        {"id": a["id"], "role": a["role"], "department": a["department"],
         "requested_tools": a["requested_tools"] or []}
        for a in agents
    ]
    return policy


@router.get("/providers")
def providers(request: Request) -> dict:
    try:
        status = _gw(request, "GET", "/providers")
    except ApiError as exc:
        if exc.status != 503:
            raise
        status = None
    return {"providers": status, "models": request.app.state.read_models.models()}


@router.get("/credentials")
def credentials(request: Request) -> list[dict]:
    """Connected accounts as the gateway describes them (no secret values)."""
    return _gw(request, "GET", "/credentials")
