"""Passkey sign-in, sessions, passkeys and recovery (api-spec §2, §3.8).

Setup and break-glass recovery: a console-issued setup code or an offline
recovery code opens a short recovery-scope session that can only register (and
revoke) passkeys. Registering a passkey in that session upgrades it to a full
session.
"""

import uuid

from fastapi import APIRouter, Depends, Request, Response

from apps.api.security import (
    ApiError,
    clear_session_cookie,
    current_session,
    require_any_session,
    require_founder,
    session_token,
    set_session_cookie,
)
from core.contracts.api import (
    RegistrationFinish,
    RegistrationOptionsRequest,
    SetupCode,
    StepUpOnly,
    StepUpRequest,
)
from core.contracts.approvals import StepUpAssertion, StepUpOptions
from core.identity.domain.challenges import (
    passkey_add_subject,
    passkey_revoke_subject,
    recovery_codes_subject,
)
from core.identity.domain.entities import Session, SessionScope
from core.identity.domain.exceptions import (
    AuthenticationFailedError,
    FounderNotEnrolledError,
    PasskeyPolicyError,
)
from core.identity.domain.policy import MIN_PASSKEYS, RECOVERY_SESSION_TTL, SESSION_TTL
from core.identity.domain.tokens import csrf_token_for

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _identity(request: Request):
    return request.app.state.identity


def _fail(exc: Exception) -> ApiError:
    if isinstance(exc, (AuthenticationFailedError, FounderNotEnrolledError)):
        return ApiError(401, "unauthenticated", str(exc))
    if isinstance(exc, PasskeyPolicyError):
        return ApiError(409, "conflict", str(exc))
    raise exc


def _verify_step_up(request: Request, subject: str, step_up: StepUpAssertion | None) -> None:
    if step_up is None:
        raise ApiError(403, "step_up_required", "confirm this action with your passkey")
    try:
        _identity(request).ceremonies.verify_step_up(step_up.challenge_id, subject, step_up.credential)
    except AuthenticationFailedError as exc:
        raise ApiError(403, "step_up_required", str(exc)) from exc


def _open(response: Response, request: Request, scope: SessionScope) -> str:
    token = _identity(request).sessions.open(scope)
    ttl = SESSION_TTL if scope is SessionScope.FULL else RECOVERY_SESSION_TTL
    set_session_cookie(response, token, int(ttl.total_seconds()))
    return token


@router.get("/state")
def state(request: Request) -> dict:
    identity = _identity(request)
    founder = identity.store.get_founder()
    session = current_session(request)
    body = {
        "enrolled": founder is not None,
        "display_name": None if founder is None else founder.display_name,
        "authenticated": session is not None,
        "scope": None if session is None else session.scope.value,
        "passkeys": 0,
        "min_passkeys": MIN_PASSKEYS,
    }
    if session is not None:
        body["passkeys"] = len(identity.passkeys.list())
        body["expires_at"] = session.expires_at.isoformat()
        # Held in memory by the PWA and sent back as X-CSRF-Token.
        body["csrf_token"] = csrf_token_for(session_token(request) or "")
        body["recovery_codes_left"] = identity.recovery.unused_codes()
    return body


@router.post("/setup")
def setup(body: SetupCode, response: Response, request: Request) -> dict:
    """Exchange a console-issued setup code for its recovery-scope session."""
    try:
        session = _identity(request).recovery.redeem_setup_token(body.code.strip())
    except AuthenticationFailedError as exc:
        raise _fail(exc) from exc
    remaining = int((session.expires_at - session.created_at).total_seconds())
    set_session_cookie(response, body.code.strip(), max(remaining, 60))
    return {"scope": session.scope.value}


@router.post("/recovery")
def recovery(body: SetupCode, response: Response, request: Request) -> dict:
    try:
        token = _identity(request).recovery.redeem_code(body.code)
    except AuthenticationFailedError as exc:
        raise _fail(exc) from exc
    set_session_cookie(response, token, int(RECOVERY_SESSION_TTL.total_seconds()))
    return {"scope": SessionScope.RECOVERY.value}


@router.post("/login/options", response_model=StepUpOptions)
def login_options(request: Request) -> StepUpOptions:
    challenge_id, options = _identity(request).ceremonies.begin_login()
    return StepUpOptions(challenge_id=challenge_id, options=options)


@router.post("/login/finish")
def login_finish(body: StepUpAssertion, response: Response, request: Request) -> dict:
    try:
        _identity(request).ceremonies.finish_login(body.challenge_id, body.credential)
    except AuthenticationFailedError as exc:
        raise _fail(exc) from exc
    _open(response, request, SessionScope.FULL)
    return {"scope": SessionScope.FULL.value}


@router.post("/logout")
def logout(response: Response, request: Request, session: Session = Depends(require_any_session)) -> dict:
    _identity(request).sessions.revoke(session.id)
    clear_session_cookie(response)
    return {"signed_out": True}


@router.post("/step-up/options", response_model=StepUpOptions)
def step_up_options(body: StepUpRequest, request: Request,
                    _: Session = Depends(require_founder)) -> StepUpOptions:
    if body.action == "passkey_add":
        subject = passkey_add_subject()
    elif body.action == "recovery_codes":
        subject = recovery_codes_subject()
    else:
        if body.target_id is None:
            raise ApiError(422, "validation_failed", "target_id is required")
        subject = passkey_revoke_subject(body.target_id)
    challenge_id, options = _identity(request).ceremonies.begin_step_up(subject)
    return StepUpOptions(challenge_id=challenge_id, options=options)


@router.post("/register/options", response_model=StepUpOptions)
def register_options(body: RegistrationOptionsRequest, request: Request,
                     session: Session = Depends(require_any_session)) -> StepUpOptions:
    if session.scope is SessionScope.FULL:
        _verify_step_up(request, passkey_add_subject(), body.step_up)
    try:
        challenge_id, options = _identity(request).ceremonies.begin_registration()
    except FounderNotEnrolledError as exc:
        raise _fail(exc) from exc
    return StepUpOptions(challenge_id=challenge_id, options=options)


@router.post("/register/finish")
def register_finish(body: RegistrationFinish, response: Response, request: Request,
                    session: Session = Depends(require_any_session)) -> dict:
    identity = _identity(request)
    try:
        passkey = identity.ceremonies.finish_registration(
            body.challenge_id, body.credential, body.label
        )
    except AuthenticationFailedError as exc:
        raise _fail(exc) from exc
    if session.scope is SessionScope.RECOVERY:
        # The new passkey was just verified with user verification: the
        # recovery session becomes a normal one.
        identity.sessions.revoke(session.id)
        _open(response, request, SessionScope.FULL)
    return {"passkey_id": str(passkey.id), "label": passkey.label}


@router.get("/passkeys")
def passkeys(request: Request, _: Session = Depends(require_any_session)) -> list[dict]:
    return [
        {"id": str(p.id), "label": p.label, "created_at": p.created_at.isoformat(),
         "last_used_at": None if p.last_used_at is None else p.last_used_at.isoformat()}
        for p in _identity(request).passkeys.list()
    ]


@router.post("/passkeys/{passkey_id}/revoke")
def revoke_passkey(passkey_id: uuid.UUID, body: StepUpOnly, request: Request,
                   session: Session = Depends(require_any_session)) -> dict:
    # In a recovery session the lost passkeys cannot confirm anything.
    if session.scope is SessionScope.FULL:
        _verify_step_up(request, passkey_revoke_subject(passkey_id), body.step_up)
    try:
        _identity(request).passkeys.revoke(passkey_id)
    except PasskeyPolicyError as exc:
        raise _fail(exc) from exc
    return {"revoked": str(passkey_id)}


@router.post("/recovery-codes")
def recovery_codes(body: StepUpOnly, request: Request,
                   _: Session = Depends(require_founder)) -> dict:
    _verify_step_up(request, recovery_codes_subject(), body.step_up)
    # Shown once; only hashes are stored.
    return {"codes": _identity(request).recovery.regenerate_codes()}


@router.get("/sessions")
def sessions(request: Request, session: Session = Depends(require_founder)) -> list[dict]:
    return [
        {"id": str(s.id), "scope": s.scope.value, "created_at": s.created_at.isoformat(),
         "expires_at": s.expires_at.isoformat(), "current": s.id == session.id}
        for s in _identity(request).sessions.list_active()
    ]


@router.post("/sessions/{session_id}/revoke")
def revoke_session(session_id: uuid.UUID, request: Request,
                   _: Session = Depends(require_founder)) -> dict:
    if not _identity(request).sessions.revoke(session_id):
        raise ApiError(404, "not_found", "no such active session")
    return {"revoked": str(session_id)}
