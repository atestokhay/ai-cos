"""Commands and queries of the founder's control panel. Every route needs a
full founder session; every mutation also the CSRF token. Commands are stored
as typed records and carried out by the Orchestrator (worker)."""

import asyncio
import json
import uuid

import anyio
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse

from apps.api.read_models import ReadModels
from apps.api.security import ApiError, current_session, require_founder
from apps.api.store import CommandStore
from core.contracts.api import (
    AmendmentRequest,
    ClarificationAnswer,
    ControlRequest,
    MemoryEntryRequest,
    MemoryReview,
    NewProjectRequest,
    QuestionRequest,
)
from core.identity.domain.entities import Session, SessionScope
from core.memory_engine.domain.entities import (
    MemoryKind,
    MemoryScope,
    MemoryStatus,
)
from core.memory_engine.domain.rules import MemoryRuleError

router = APIRouter(prefix="/api", tags=["founder"], dependencies=[Depends(require_founder)])
# The stream authenticates itself (it must keep checking while open).
stream_router = APIRouter(prefix="/api", tags=["events"])


def _read(request: Request) -> ReadModels:
    return request.app.state.read_models


def _commands(request: Request) -> CommandStore:
    return request.app.state.commands


def _found(value, what: str):
    if value is None:
        raise ApiError(404, "not_found", f"{what} not found")
    return value


# -- commands ---------------------------------------------------------------
@router.post("/projects", status_code=201)
def new_project(body: NewProjectRequest, request: Request) -> dict:
    return _commands(request).new_project(body.name, body.business_line, body.specification)


@router.post("/projects/{project_id}/amendments", status_code=201)
def amend(project_id: uuid.UUID, body: AmendmentRequest, request: Request) -> dict:
    return _commands(request).amend(project_id, body.specification)


@router.post("/clarifications/{clarification_id}/answer", status_code=201)
def answer(clarification_id: uuid.UUID, body: ClarificationAnswer, request: Request) -> dict:
    return _commands(request).answer_clarification(clarification_id, body.answer)


@router.post("/questions", status_code=201)
def question(body: QuestionRequest, request: Request) -> dict:
    return _commands(request).question(body.text, body.project_id)


@router.post("/control", status_code=201)
def control(body: ControlRequest, request: Request) -> dict:
    if body.target_type == "project" and body.action not in ("pause", "resume", "cancel"):
        raise ApiError(422, "validation_failed", f"a project cannot be '{body.action}'")
    if body.target_type == "department" and body.action not in ("pause", "resume"):
        raise ApiError(422, "validation_failed", f"a department cannot be '{body.action}'")
    if body.target_type == "task" and body.action in ("pause", "resume"):
        raise ApiError(422, "validation_failed", "pause a task's project or department instead")
    if body.action == "note" and not body.text.strip():
        raise ApiError(422, "validation_failed", "a note needs text")
    project_id = body.target_id if body.target_type == "project" else None
    return _commands(request).control(body.model_dump(), project_id)


@router.get("/commands")
def commands(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> list[dict]:
    return _read(request).commands(limit)


# -- queries ------------------------------------------------------------------
@router.get("/overview")
def overview(request: Request) -> dict:
    return _read(request).overview()


@router.get("/inbox")
def inbox(request: Request) -> dict:
    return _read(request).inbox()


@router.get("/projects")
def projects(request: Request) -> list[dict]:
    return _read(request).projects()


@router.get("/projects/{project_id}")
def project(project_id: uuid.UUID, request: Request) -> dict:
    return _found(_read(request).project(project_id), "project")


@router.get("/projects/{project_id}/specs/{number}")
def spec(project_id: uuid.UUID, number: int, request: Request) -> dict:
    return _found(_read(request).spec(project_id, number), "specification version")


@router.get("/tasks")
def tasks(request: Request, state: str | None = Query(default=None, max_length=20),
          project_id: uuid.UUID | None = None) -> list[dict]:
    return _read(request).tasks(project_id=project_id, state=state)


@router.get("/tasks/{task_id}")
def task(task_id: uuid.UUID, request: Request) -> dict:
    return _found(_read(request).task(task_id), "task")


@router.get("/company")
def company(request: Request) -> dict:
    return _read(request).company()


@router.get("/usage")
def usage(request: Request) -> dict:
    return _read(request).usage()


@router.get("/models")
def models(request: Request) -> list[dict]:
    return _read(request).models()


@router.get("/events")
def events(request: Request, after: int | None = Query(default=None, ge=0),
           limit: int = Query(default=100, ge=1, le=500)) -> list[dict]:
    return _read(request).events(after=after, limit=limit)


@router.get("/system")
def system(request: Request) -> dict:
    status = _read(request).system()
    status["gateway_reachable"] = request.app.state.gateway.ping()
    status["database"] = request.app.state.check_readiness().value
    return status


# -- memory -------------------------------------------------------------------
@router.get("/memory")
def memory(request: Request, status: str | None = Query(default=None, max_length=20)) -> list[dict]:
    return _read(request).memory(status)


@router.post("/memory", status_code=201)
def add_memory(body: MemoryEntryRequest, request: Request) -> dict:
    """Knowledge the founder writes is approved by its author's authority."""
    try:
        entry = request.app.state.record_memory.execute(
            kind=MemoryKind(body.kind),
            scope=MemoryScope(body.scope),
            scope_id=body.scope_id,
            content=body.content,
            source=body.source,
            author="founder",
            status=MemoryStatus.APPROVED,
        )
    except MemoryRuleError as exc:
        raise ApiError(422, "validation_failed", str(exc)) from exc
    if entry is None:
        raise ApiError(409, "conflict", "an entry with this kind and source already exists")
    return {"id": str(entry.id)}


@router.post("/memory/{entry_id}/review")
def review_memory(entry_id: uuid.UUID, body: MemoryReview, request: Request) -> dict:
    try:
        entry = request.app.state.review_memory.execute(entry_id, MemoryStatus(body.decision), "founder")
    except MemoryRuleError as exc:
        raise ApiError(409, "conflict", str(exc)) from exc
    return {"id": str(entry.id), "status": entry.status.value}


# -- live updates (api-spec §4) ---------------------------------------------------
_POLL_SECONDS = 2.0
_RECHECK_EVERY = 15  # polls between session re-checks


@stream_router.get("/events/stream")
async def stream(request: Request, after: int | None = Query(default=None, ge=0),
                 last_event_id: str | None = Header(default=None)) -> StreamingResponse:
    session = current_session(request)
    if session is None or session.scope is not SessionScope.FULL:
        raise ApiError(401, "unauthenticated", "sign in with a passkey")
    read = _read(request)
    cursor = after
    if last_event_id and last_event_id.isdigit():
        cursor = int(last_event_id)  # resume after a reconnect
    if cursor is None:
        cursor = await anyio.to_thread.run_sync(read.latest_event_id)
    sessions = request.app.state.identity.sessions
    token = request.cookies.get("aicos_session")

    async def generate():
        nonlocal cursor
        yield "retry: 5000\n\n"
        polls = 0
        while not await request.is_disconnected():
            rows = await anyio.to_thread.run_sync(lambda: read.events(after=cursor, limit=200))
            for row in rows:
                cursor = row["id"]
                yield f"id: {row['id']}\ndata: {json.dumps(row)}\n\n"
            polls += 1
            if polls % _RECHECK_EVERY == 0:
                live: Session | None = await anyio.to_thread.run_sync(sessions.authenticate, token)
                if live is None:
                    yield 'data: {"type": "session.expired"}\n\n'
                    return
                yield ": keep-alive\n\n"
            await asyncio.sleep(_POLL_SECONDS)

    return StreamingResponse(
        generate(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
