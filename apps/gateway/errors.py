"""Map gateway errors to HTTP so a caller can tell a refusal from an outage.

4xx: the call was refused and retrying will not help. 503: transient.
Messages never include secrets; provider errors carry only their class name.
"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from apps.gateway.adapters.base import (
    BudgetExceededError,
    CircuitBreakerOpenError,
    GovernanceDeniedError,
    ProviderAuthError,
    ProviderClientError,
    ProviderTransientError,
    ProviderValidationError,
)
from core.tool_registry.domain.tools import ToolArgumentError


def _response(status: int, error: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": error, "detail": detail})


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(BudgetExceededError)
    def _budget(request: Request, exc: BudgetExceededError) -> JSONResponse:
        return _response(403, "budget_exceeded", str(exc))

    @app.exception_handler(GovernanceDeniedError)
    def _denied(request: Request, exc: GovernanceDeniedError) -> JSONResponse:
        return _response(403, "governance_denied", str(exc))

    @app.exception_handler(ToolArgumentError)
    def _arguments(request: Request, exc: ToolArgumentError) -> JSONResponse:
        return _response(422, "invalid_arguments", str(exc))

    @app.exception_handler(ProviderValidationError)
    def _validation(request: Request, exc: ProviderValidationError) -> JSONResponse:
        return _response(422, "provider_validation", str(exc))

    @app.exception_handler(ProviderAuthError)
    def _auth(request: Request, exc: ProviderAuthError) -> JSONResponse:
        return _response(502, "provider_auth", type(exc).__name__)

    @app.exception_handler(ProviderClientError)
    def _client(request: Request, exc: ProviderClientError) -> JSONResponse:
        return _response(422, "provider_rejected", type(exc).__name__)

    @app.exception_handler(ProviderTransientError)
    def _transient(request: Request, exc: ProviderTransientError) -> JSONResponse:
        return _response(503, "provider_unavailable", type(exc).__name__)

    @app.exception_handler(CircuitBreakerOpenError)
    def _circuit(request: Request, exc: CircuitBreakerOpenError) -> JSONResponse:
        return _response(503, "circuit_open", type(exc).__name__)
