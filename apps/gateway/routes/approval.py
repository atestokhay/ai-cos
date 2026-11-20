"""Internal approval routes for the worker (X-Internal-Secret). The worker can
open an approval for an L3 action, read its status and consume it; it can
never approve one."""

import uuid

from fastapi import APIRouter, Header, HTTPException, Request

from apps.gateway.routes.model import _check_auth
from core.contracts.approvals import ApprovalConsumeRequest, ApprovalOpenRequest, ApprovalState

router = APIRouter(prefix="/internal/approval", tags=["approval"])


@router.post("", response_model=ApprovalState)
def open_approval(
    body: ApprovalOpenRequest, request: Request, x_internal_secret: str | None = Header(default=None)
) -> ApprovalState:
    _check_auth(request, x_internal_secret)
    return request.app.state.founder.open_approval(body)


@router.get("/{approval_id}", response_model=ApprovalState)
def approval_state(
    approval_id: uuid.UUID, request: Request, x_internal_secret: str | None = Header(default=None)
) -> ApprovalState:
    _check_auth(request, x_internal_secret)
    state = request.app.state.founder.approval_state(approval_id)
    if state is None:
        raise HTTPException(status_code=404, detail="approval not found")
    return state


@router.post("/{approval_id}/consume", response_model=ApprovalState)
def consume(
    approval_id: uuid.UUID,
    body: ApprovalConsumeRequest,
    request: Request,
    x_internal_secret: str | None = Header(default=None),
) -> ApprovalState:
    _check_auth(request, x_internal_secret)
    services = request.app.state.founder
    services.consume(approval_id, body.payload)
    return services.approval_state(approval_id)
