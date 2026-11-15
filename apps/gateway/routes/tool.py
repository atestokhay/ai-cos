"""Internal tool routes. All endpoints require the X-Internal-Secret header."""

from fastapi import APIRouter, Header, Request

from apps.gateway.routes.model import _check_auth
from core.contracts.tools import (
    EffectiveToolsRequest,
    EffectiveToolsResponse,
    ToolCallRequest,
    ToolCallResponse,
)

router = APIRouter(prefix="/internal/tool", tags=["tool"])


@router.post("/effective", response_model=EffectiveToolsResponse)
def effective(
    body: EffectiveToolsRequest,
    request: Request,
    x_internal_secret: str | None = Header(default=None),
) -> EffectiveToolsResponse:
    _check_auth(request, x_internal_secret)
    tools = request.app.state.tool_dispatcher.effective_tools(body.agent_version_id)
    return EffectiveToolsResponse(tools=tools)


@router.post("/execute", response_model=ToolCallResponse)
def execute(
    call: ToolCallRequest,
    request: Request,
    x_internal_secret: str | None = Header(default=None),
) -> ToolCallResponse:
    _check_auth(request, x_internal_secret)
    return request.app.state.tool_dispatcher.execute_tool(call)
