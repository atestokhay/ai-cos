"""A mock Runner for the test suite ONLY. It checks signatures with the real
verifier and answers with a canned result; it executes nothing. It must never
be wired into the gateway, the worker or compose."""

import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from core.contracts.runner import RunRequest, RunResult
from core.runner_protocol.domain.signing import ReplayGuard, SignatureRejected
from core.runner_protocol.infrastructure.ed25519 import RequestVerifier


def mock_runner(public_keys: dict[str, str], clock=time.time, respond=None) -> FastAPI:
    app = FastAPI()
    verifier = RequestVerifier(public_keys, ReplayGuard(clock))
    app.state.received = []

    @app.post("/v1/runs")
    async def runs(request: Request):
        body = await request.body()
        try:
            verifier.verify("POST", "/v1/runs", dict(request.headers), body)
        except SignatureRejected as exc:
            return JSONResponse({"error": "unauthorized", "detail": str(exc)}, status_code=401)
        run = RunRequest.model_validate_json(body)
        app.state.received.append(run)
        result = respond(run) if respond else RunResult(
            request_id=run.request_id, exit_code=0, timed_out=False, stdout="ok\n", stderr="",
            duration_seconds=0.01)
        return result.model_dump(mode="json")

    return app
