"""The gateway's client for the Runner (architecture §4.2): every request is
signed with the gateway's Ed25519 key; the Runner holds only the public key.

NOT WIRED into the running gateway or any worker path: there is no Runner
host yet (ADR-0008, overnight E). Production use is forbidden until the
Runner runs on its own host (§4.2). Tests drive it against a mock Runner that
exists only in the test suite.
"""

import json

import httpx
from pydantic import ValidationError

from core.contracts.runner import MAX_OUTPUT_BYTES, RunRequest, RunResult
from core.runner_protocol.infrastructure.ed25519 import RequestSigner

RUNS_PATH = "/v1/runs"


class RunnerUnavailableError(Exception):
    """Transient: the Runner did not answer or failed."""


class RunnerRejectedError(Exception):
    """The Runner refused the request (signature, validation or policy)."""


class RunnerClient:
    def __init__(self, client: httpx.Client, signer: RequestSigner) -> None:
        self._client = client
        self._signer = signer

    def run(self, request: RunRequest) -> RunResult:
        body = json.dumps(request.model_dump(mode="json"), sort_keys=True,
                          separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json",
                   **self._signer.headers("POST", RUNS_PATH, body)}
        try:
            response = self._client.post(RUNS_PATH, content=body, headers=headers)
        except httpx.HTTPError as exc:
            raise RunnerUnavailableError(type(exc).__name__) from exc
        if response.status_code >= 500:
            raise RunnerUnavailableError(f"runner error {response.status_code}")
        if response.status_code != 200:
            raise RunnerRejectedError(f"runner refused the request ({response.status_code})")
        if len(response.content) > 4 * MAX_OUTPUT_BYTES:
            raise RunnerRejectedError("runner response too large")
        try:
            result = RunResult.model_validate(response.json())
        except (ValidationError, ValueError) as exc:
            raise RunnerRejectedError("runner response does not match the contract") from exc
        if result.request_id != request.request_id:
            raise RunnerRejectedError("runner answered a different request")
        return result
