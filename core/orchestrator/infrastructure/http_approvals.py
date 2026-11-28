"""ApprovalGatewayPort over HTTP. Authenticated with the worker's internal
secret: it can open, read and consume approvals, never decide one."""

import uuid
from typing import Any

import httpx

from core.contracts.approvals import ApprovalConsumeRequest, ApprovalOpenRequest, ApprovalState
from core.orchestrator.application.ports import ApprovalNotConsumableError
from core.task_queue.domain.exceptions import TransientExecutionError

_AUTH_HEADER = "X-Internal-Secret"


class HttpApprovalGateway:
    def __init__(self, client: httpx.Client, internal_secret: str) -> None:
        self._client = client
        self._headers = {_AUTH_HEADER: internal_secret}

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        try:
            return self._client.request(method, path, json=body, headers=self._headers)
        except httpx.HTTPError as exc:
            raise TransientExecutionError(f"gateway unreachable: {type(exc).__name__}") from exc

    def open(self, tool: str, payload: dict[str, Any], requested_by: str,
             expiry_minutes: int) -> ApprovalState:
        body = ApprovalOpenRequest(tool=tool, payload=payload, requested_by=requested_by,
                                   expiry_minutes=expiry_minutes)
        response = self._request("POST", "/internal/approval", body.model_dump(mode="json"))
        if response.status_code != 200:
            raise TransientExecutionError(f"opening an approval failed: HTTP {response.status_code}")
        return ApprovalState.model_validate(response.json())

    def state(self, approval_id: uuid.UUID) -> ApprovalState | None:
        response = self._request("GET", f"/internal/approval/{approval_id}")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise TransientExecutionError(f"reading an approval failed: HTTP {response.status_code}")
        return ApprovalState.model_validate(response.json())

    def consume(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> ApprovalState:
        body = ApprovalConsumeRequest(payload=payload)
        response = self._request(
            "POST", f"/internal/approval/{approval_id}/consume", body.model_dump(mode="json")
        )
        if response.status_code == 409:
            raise ApprovalNotConsumableError(response.json().get("detail", "not consumable"))
        if response.status_code != 200:
            raise TransientExecutionError(f"consuming an approval failed: HTTP {response.status_code}")
        return ApprovalState.model_validate(response.json())
