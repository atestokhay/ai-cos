"""API composition root: the only place where infrastructure is wired in."""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from apps.api.gateway import GatewayClient
from apps.api.read_models import ReadModels
from apps.api.routes import auth, founder, governance, health, push
from apps.api.security import ApiError, EdgeMiddleware, RateLimiter, error
from apps.api.store import CommandStore
from core.foundation.config import ApiSettings, DatabaseSettings, WebAuthnSettings
from core.foundation.database import create_database_engine
from core.health.application.check_readiness import CheckReadiness
from core.health.domain.status import HealthStatus
from core.health.infrastructure.sql_probe import SqlDatabaseProbe
from core.identity.application.use_cases import Ceremonies, Passkeys, Recovery, Sessions
from core.identity.infrastructure.sql_identity import SqlIdentityStore
from core.identity.infrastructure.webauthn_adapter import PyWebAuthnAdapter
from core.memory_engine.application.use_cases import RecordMemory, ReviewMemory
from core.memory_engine.infrastructure.sql_memory import SqlMemoryStore
from core.notifications.infrastructure.sql_notifications import SqlSubscriptionStore

_log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class ApiRuntimeSettings(ApiSettings):
    # The gateway's founder routes; reached on the backend network only.
    gateway_url: str = Field(default="http://gateway:8100", min_length=1)
    gateway_timeout_seconds: float = Field(default=15.0, gt=0)


@dataclass
class Identity:
    store: SqlIdentityStore
    sessions: Sessions
    ceremonies: Ceremonies
    passkeys: Passkeys
    recovery: Recovery


def build_identity(engine, webauthn: WebAuthnSettings) -> Identity:
    store = SqlIdentityStore(engine)
    sessions = Sessions(store)
    adapter = PyWebAuthnAdapter(webauthn.webauthn_rp_id, webauthn.webauthn_rp_name, webauthn.origins)
    return Identity(
        store=store,
        sessions=sessions,
        ceremonies=Ceremonies(store, adapter),
        passkeys=Passkeys(store),
        recovery=Recovery(store, sessions),
    )


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api(request: Request, exc: ApiError):
        return error(exc.status, exc.code, exc.detail, request)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
        return error(422, "validation_failed", f"{where}: {first.get('msg', 'invalid')}".strip(": "), request)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "error")
        return error(exc.status_code, code, str(exc.detail), request)

    @app.exception_handler(Exception)
    async def _internal(request: Request, exc: Exception):
        _log.exception("api.internal_error request_id=%s", getattr(request.state, "request_id", ""))
        return error(500, "internal_error", "internal error; see the server log", request)


def create_app(
    settings: ApiSettings | None = None,
    check_readiness: Callable[[], HealthStatus] | None = None,
) -> FastAPI:
    settings = settings or ApiRuntimeSettings()
    logging.basicConfig(level=settings.log_level)
    docs_enabled = settings.api_docs_enabled

    engine = None
    gateway_http = None
    if check_readiness is None:
        engine = create_database_engine(DatabaseSettings())
        check_readiness = CheckReadiness(SqlDatabaseProbe(engine))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if gateway_http is not None:
            gateway_http.close()
        if engine is not None:
            engine.dispose()

    app = FastAPI(
        title="AI-COS API",
        debug=settings.app_debug,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.state.check_readiness = check_readiness
    _install_error_handlers(app)
    app.include_router(health.router)

    if engine is None:
        # Health-only app (unit tests of the health routes).
        return app

    runtime = settings if isinstance(settings, ApiRuntimeSettings) else ApiRuntimeSettings()
    webauthn = WebAuthnSettings()
    gateway_http = httpx.Client(base_url=runtime.gateway_url, timeout=runtime.gateway_timeout_seconds)
    memory = SqlMemoryStore(engine)
    app.state.identity = build_identity(engine, webauthn)
    app.state.sessions = app.state.identity.sessions
    app.state.read_models = ReadModels(engine)
    app.state.commands = CommandStore(engine)
    app.state.gateway = GatewayClient(gateway_http)
    app.state.record_memory = RecordMemory(memory)
    app.state.review_memory = ReviewMemory(memory)
    app.state.push_subscriptions = SqlSubscriptionStore(engine)

    app.state.rate_limiter = RateLimiter()
    app.add_middleware(EdgeMiddleware, limiter=app.state.rate_limiter, allowed_origins=webauthn.origins)
    app.include_router(auth.router)
    app.include_router(founder.router)
    app.include_router(founder.stream_router)
    app.include_router(governance.router)
    app.include_router(push.router)
    if WEB_DIR.is_dir():
        app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
