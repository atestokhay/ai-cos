"""The API's client for the gateway's founder routes.

The API holds no gateway credential: it forwards the founder's own session
token, which the gateway checks itself. Approve, budget and resume also carry
a passkey assertion the gateway verifies; the API cannot forge either.
"""

from typing import Any

import httpx

from apps.api.security import ApiError

_PASSTHROUGH = {401, 403, 404, 409, 422, 503}


class GatewayClient:
    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def request(
        self, method: str, path: str, session_token: str, *,
        json: dict[str, Any] | None = None, params: dict[str, Any] | None = None,
    ) -> Any:
        try:
            response = self._client.request(
                method, f"/founder{path}", json=json, params=params,
                headers={"X-Founder-Session": session_token},
            )
        except httpx.HTTPError as exc:
            raise ApiError(503, "gateway_unavailable",
                           f"the gateway did not answer ({type(exc).__name__})") from exc
        if response.status_code < 400:
            return response.json()
        try:
            body = response.json()
        except ValueError:
            body = {}
        code = str(body.get("error") or "gateway_error")
        detail = body.get("detail")
        if not isinstance(detail, str):
            detail = "the gateway rejected the request"
        if response.status_code == 422 and code == "gateway_error":
            code = "validation_failed"
        status = response.status_code if response.status_code in _PASSTHROUGH else 502
        raise ApiError(status, code, detail)

    def ping(self) -> bool:
        try:
            # Any answer proves the gateway is up; without a session it is 401.
            self._client.get("/founder/emergency", timeout=2.0)
        except httpx.HTTPError:
            return False
        return True
