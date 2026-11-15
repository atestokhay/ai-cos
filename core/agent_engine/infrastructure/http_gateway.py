"""GatewayPort over HTTP. The gateway is a separate, privileged process; this
client holds only the internal shared secret, never a provider credential."""

import uuid
from typing import Any

import httpx

from core.agent_engine.domain.exceptions import GatewayDeniedError
from core.contracts.model_router import ModelCallRequest, ModelCallResponse, ToolDefinition
from core.contracts.tools import (
    EffectiveToolsRequest,
    EffectiveToolsResponse,
    ToolCallRequest,
    ToolCallResponse,
)
from core.task_queue.domain.exceptions import TransientExecutionError

_AUTH_HEADER = "X-Internal-Secret"


class HttpGatewayClient:
    def __init__(self, client: httpx.Client, internal_secret: str) -> None:
        self._client = client
        self._headers = {_AUTH_HEADER: internal_secret}

    def effective_tools(self, agent_version_id: uuid.UUID) -> list[ToolDefinition]:
        body = EffectiveToolsRequest(agent_version_id=agent_version_id)
        data = self._post("/internal/tool/effective", body.model_dump(mode="json"))
        return list(EffectiveToolsResponse.model_validate(data).tools)

    def call_model(self, request: ModelCallRequest) -> ModelCallResponse:
        data = self._post("/internal/model/execute", request.model_dump(mode="json"))
        return ModelCallResponse.model_validate(data)

    def call_tool(
        self,
        agent_version_id: uuid.UUID,
        run_id: uuid.UUID,
        worker_id: uuid.UUID,
        tool: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        body = ToolCallRequest(
            agent_version_id=agent_version_id,
            run_id=run_id,
            worker_id=worker_id,
            tool=tool,
            arguments=arguments,
        )
        data = self._post("/internal/tool/execute", body.model_dump(mode="json"))
        return ToolCallResponse.model_validate(data).result

    def _post(self, path: str, body: dict[str, Any]) -> Any:
        try:
            response = self._client.post(path, json=body, headers=self._headers)
        except httpx.HTTPError as exc:
            raise TransientExecutionError(
                f"gateway unreachable: {type(exc).__name__}"
            ) from exc
        if response.status_code < 400:
            return response.json()
        if response.status_code >= 500:
            raise TransientExecutionError(f"gateway error {response.status_code}")
        # 4xx: the gateway refused the call. Not retried.
        code, detail = "rejected", f"HTTP {response.status_code}"
        try:
            payload = response.json()
            if isinstance(payload, dict):
                code = str(payload.get("error", code))
                detail = str(payload.get("detail", detail))
        except ValueError:
            pass
        raise GatewayDeniedError(code, detail)
