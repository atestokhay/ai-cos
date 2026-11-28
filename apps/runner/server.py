"""The Runner's HTTP service: one endpoint, signed requests only.

PRODUCTION USE IS FORBIDDEN UNTIL THE RUNNER IS DEPLOYED ON ITS OWN HOST
(architecture §4.2). `create_app()` refuses to start otherwise. It is not in
compose and nothing in the gateway or the worker calls it yet.

    AICOS_RUNNER_ISOLATED_HOST=1 RUNNER_VERIFY_KEY=... RUNNER_IMAGES=python:3.12-slim \\
        uvicorn --factory apps.runner.server:create_app --port 8200
"""

import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from apps.runner.guard import check_isolated_host
from apps.runner.sandbox import Sandbox, SandboxConfig, SandboxRefused
from core.contracts.runner import RunRequest
from core.runner_protocol.domain.signing import ReplayGuard, SignatureRejected
from core.runner_protocol.infrastructure.ed25519 import RequestVerifier

MAX_BODY_BYTES = 120 * 1024 * 1024


def build_app(verifier: RequestVerifier, sandbox: Sandbox) -> FastAPI:
    app = FastAPI(title="AI-COS Runner", docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/v1/runs")
    async def runs(request: Request):
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse({"error": "too_large"}, status_code=413)
        try:
            verifier.verify("POST", "/v1/runs", dict(request.headers), body)
        except SignatureRejected:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            run = RunRequest.model_validate_json(body)
            result = sandbox.run(run)
        except ValidationError:
            return JSONResponse({"error": "invalid_request"}, status_code=422)
        except SandboxRefused as exc:
            return JSONResponse({"error": "refused", "detail": str(exc)}, status_code=422)
        return result.model_dump(mode="json")

    return app


def create_app() -> FastAPI:
    import os

    check_isolated_host()
    keys = {f"gateway-{i}": k.strip() for i, k in
            enumerate(os.environ.get("RUNNER_VERIFY_KEY", "").split(","), start=1) if k.strip()}
    images = frozenset(i.strip() for i in os.environ.get("RUNNER_IMAGES", "").split(",") if i.strip())
    if not keys or not images:
        raise SystemExit("RUNNER_VERIFY_KEY and RUNNER_IMAGES are required")
    return build_app(RequestVerifier(keys, ReplayGuard(time.time)), Sandbox(SandboxConfig(images)))
