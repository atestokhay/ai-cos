"""Edge security for the founder API (api-spec §2, §5).

- Every response carries a strict CSP and the usual hardening headers.
- Every request gets a request id, echoed in X-Request-ID and in errors.
- Every endpoint is rate limited (in-process sliding window per client and
  bucket; one API process in V1 — a second process would need a shared store).
- Unsafe methods need an allowed Origin, and with a session, the session's
  CSRF token in X-CSRF-Token. The session cookie is HttpOnly, Secure,
  SameSite=Strict; the browser never sees a token it could store.
"""

import logging
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from core.identity.application.use_cases import Sessions
from core.identity.domain.entities import Session, SessionScope
from core.identity.domain.tokens import csrf_matches

_log = logging.getLogger(__name__)

SESSION_COOKIE = "aicos_session"
CSRF_HEADER = "x-csrf-token"
_UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; font-src 'self'; manifest-src 'self'; worker-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)

_SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Strict-Transport-Security": "max-age=31536000",
}


def error(status: int, code: str, detail: str, request: Request,
          headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": code, "detail": detail,
                 "request_id": getattr(request.state, "request_id", "")},
        headers=headers,
    )


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class RateRule:
    limit: int
    window_seconds: float


# Buckets: authentication is the tightest; reads are generous.
RATE_RULES = {
    "auth": RateRule(20, 60),
    "write": RateRule(60, 60),
    "read": RateRule(600, 60),
    "stream": RateRule(30, 60),
    "static": RateRule(600, 60),
}


class RateLimiter:
    def __init__(self, rules: dict[str, RateRule] = RATE_RULES) -> None:
        self._rules = rules
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def configure(self, rules: dict[str, RateRule]) -> None:
        with self._lock:
            self._rules = dict(rules)
            self._hits.clear()

    def check(self, client: str, bucket: str) -> float | None:
        """None if allowed; otherwise seconds until the next slot."""
        rule = self._rules[bucket]
        now = time.monotonic()
        with self._lock:
            hits = self._hits[(client, bucket)]
            while hits and now - hits[0] > rule.window_seconds:
                hits.popleft()
            if len(hits) >= rule.limit:
                return rule.window_seconds - (now - hits[0])
            hits.append(now)
            if len(self._hits) > 50_000:  # bound memory under a flood of clients
                self._hits.clear()
        return None


def bucket_for(request: Request) -> str:
    path = request.url.path
    if not path.startswith("/api/"):
        return "static"
    if path.startswith("/api/auth/"):
        return "auth"
    if path.endswith("/stream"):
        return "stream"
    return "write" if request.method in _UNSAFE else "read"


class EdgeMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, limiter: RateLimiter, allowed_origins: list[str]) -> None:
        super().__init__(app)
        self._limiter = limiter
        self._origins = set(allowed_origins)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.request_id = uuid.uuid4().hex
        client = request.client.host if request.client else "unknown"
        retry = self._limiter.check(client, bucket_for(request))
        if retry is not None:
            response = error(429, "rate_limited", "too many requests", request,
                             {"Retry-After": str(max(1, int(retry)))})
        elif request.method in _UNSAFE and request.headers.get("origin") not in self._origins:
            # Browsers send Origin on every cross-site and same-site unsafe request.
            response = error(403, "forbidden", "request origin is not allowed", request)
        else:
            response = await call_next(request)
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Request-ID"] = request.state.request_id
        return response


def session_token(request: Request) -> str | None:
    return request.cookies.get(SESSION_COOKIE)


def current_session(request: Request) -> Session | None:
    sessions: Sessions = request.app.state.sessions
    return sessions.authenticate(session_token(request))


def _check_csrf(request: Request) -> None:
    if request.method in _UNSAFE and not csrf_matches(
        session_token(request) or "", request.headers.get(CSRF_HEADER)
    ):
        raise ApiError(403, "forbidden", "missing or invalid CSRF token")


def require_founder(request: Request) -> Session:
    """A live full-scope session; for unsafe methods also the CSRF token."""
    session = current_session(request)
    if session is None:
        raise ApiError(401, "unauthenticated", "sign in with a passkey")
    if session.scope is not SessionScope.FULL:
        raise ApiError(403, "forbidden", "this session may only register a passkey")
    _check_csrf(request)
    return session


def require_any_session(request: Request) -> Session:
    """Full or recovery scope (passkey registration and revocation)."""
    session = current_session(request)
    if session is None:
        raise ApiError(401, "unauthenticated", "sign in with a passkey")
    _check_csrf(request)
    return session


def set_session_cookie(response: Response, token: str, max_age: int) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, max_age=max_age, httponly=True, secure=True,
        samesite="strict", path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
