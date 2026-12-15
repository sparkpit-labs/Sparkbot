"""Roundtable API: local rooms where the owner and AI agent seats talk.

Two kinds of callers:

* The owner, using the Sparkbot app on this computer. Owner routes need the
  ``X-Sparkbot-Local: 1`` header (a browser only sends it from an allowed
  origin, after a CORS check) and a loopback ``Host``.
* Agent seats, using a seat key (``Authorization: Bearer rts_...``). A seat can
  only read and post in its own room and pick up its own @mention jobs.

Sparkbot makes no model calls here. Agents run on the owner's computer through
``sparkbot-roundtable.py run``, which the owner starts and stops.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.core.local_access import require_local_host
from app.services.roundtable_store import (
    _UNCHANGED,
    JobConflict,
    RoundtableConflict,
    RoundtableError,
    RoundtableForbidden,
    RoundtableLocked,
    RoundtableNotFound,
    RoundtableStore,
    RoundtableUnauthorized,
    RoundtableUnavailable,
)

router = APIRouter(prefix="/roundtable", tags=["roundtable"])

LONG_POLL_MAX_SECONDS = 30
LONG_POLL_STEP_SECONDS = 1.0


def store() -> RoundtableStore:
    return RoundtableStore()


def _fail(error: Exception) -> HTTPException:
    if isinstance(error, RoundtableUnauthorized):
        return HTTPException(status.HTTP_401_UNAUTHORIZED, str(error))
    if isinstance(error, RoundtableNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(error))
    if isinstance(error, RoundtableConflict):
        return HTTPException(status.HTTP_409_CONFLICT, str(error))
    if isinstance(error, RoundtableForbidden):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(error))
    if isinstance(error, RoundtableLocked):
        return HTTPException(status.HTTP_423_LOCKED, str(error))
    if isinstance(error, RoundtableUnavailable):
        return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(error))
    return HTTPException(status.HTTP_400_BAD_REQUEST, str(error))


def require_owner(
    request: Request,
    x_sparkbot_local: str | None = Header(default=None, alias="x-sparkbot-local"),
) -> None:
    require_local_host(request)
    if x_sparkbot_local != "1":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Owner requests must come from the Sparkbot app on this computer")


def require_seat(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    require_local_host(request)
    scheme, _, key = (authorization or "").partition(" ")
    if scheme.lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or removed seat key")
    try:
        seat = store().authenticate_seat(key.strip())
    except (RoundtableForbidden, RoundtableLocked, RoundtableError) as error:
        raise _fail(error) from error
    if seat is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or removed seat key")
    return seat


def require_seat_key_only(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Authenticate seat key without blocking inactive seats yet, so tool checks can log blocks."""
    require_local_host(request)
    scheme, _, key = (authorization or "").partition(" ")
    seat = store().authenticate_seat(key.strip(), allow_inactive=True) if scheme.lower() == "bearer" else None
    if seat is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or removed seat key")
    return seat


def _conflict(error: JobConflict) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(error), "status": error.job_status})


class RoomCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class SeatCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=60)
    slug: str = Field(min_length=2, max_length=31)
    role: str = Field(default="agent", min_length=1, max_length=60)
    requester: str = Field(default="owner", min_length=1, max_length=60)
    expires_at: str | None = Field(default=None, max_length=64)
    ttl_seconds: int | None = Field(default=None, ge=1, le=31_536_000)
    tool_limit_mode: str = Field(default="off", max_length=16)
    allowed_tools: list[str] = Field(default_factory=list)


class SeatUpdate(BaseModel):
    enabled: bool | None = None
    expires_at: str | None = Field(default=None, max_length=64)
    ttl_seconds: int | None = Field(default=None, ge=1, le=31_536_000)
    tool_limit_mode: str | None = Field(default=None, max_length=16)
    allowed_tools: list[str] | None = None


class SwarmliteSettingsUpdate(BaseModel):
    max_agents: int | None = None
    default_ttl_seconds: int | None = None
    controller_enabled: bool | None = None
    controller_url: str | None = Field(default=None, max_length=300)
    controller_timeout_ms: int | None = None


class StopAllBody(BaseModel):
    reason: str | None = Field(default=None, max_length=200)
    source: str = Field(default="owner", max_length=32)
    requester: str | None = Field(default=None, max_length=60)
    stop_id: str | None = Field(default=None, max_length=128)
    stop_generation: int | None = Field(default=None, ge=1)
    controller_id: str | None = Field(default=None, max_length=128)
    revoke_seat_ids: list[str] | None = None


class RevokeSeatBody(BaseModel):
    seat_id: str | None = Field(default=None, max_length=64)
    room_id: str | None = Field(default=None, max_length=64)
    slug: str | None = Field(default=None, max_length=31)
    reason: str | None = Field(default=None, max_length=200)


class ToolCheckBody(BaseModel):
    tool_name: str = Field(min_length=1, max_length=120)
    arguments_summary: str | None = Field(default=None, max_length=200)


class OwnerMessage(BaseModel):
    content: str = Field(min_length=1, max_length=8000)
    sender_name: str = Field(default="Owner", min_length=1, max_length=60)


class SeatMessage(BaseModel):
    content: str = Field(min_length=1, max_length=8000)
    reply_to_id: str | None = Field(default=None, max_length=64)


class PauseBody(BaseModel):
    paused: bool


class ClaimBody(BaseModel):
    claim_token: str = Field(min_length=1, max_length=200)


class HeartbeatBody(ClaimBody):
    note: str | None = Field(default=None, max_length=120)


class CompleteBody(ClaimBody):
    content: str = Field(min_length=1, max_length=8000)


class FailBody(ClaimBody):
    error: str = Field(default="failed", max_length=200)
    retry: bool = False


# -- owner ------------------------------------------------------------------

owner = APIRouter(dependencies=[Depends(require_owner)])


@owner.get("/swarmlite/status")
def swarmlite_status() -> dict[str, Any]:
    return store().get_swarmlite_status()


@owner.patch("/swarmlite/settings")
def update_swarmlite_settings(payload: SwarmliteSettingsUpdate) -> dict[str, Any]:
    fields = payload.model_fields_set
    try:
        return store().update_swarmlite_settings(
            max_agents=payload.max_agents if "max_agents" in fields else _UNCHANGED,
            default_ttl_seconds=payload.default_ttl_seconds if "default_ttl_seconds" in fields else _UNCHANGED,
            controller_enabled=payload.controller_enabled if "controller_enabled" in fields else _UNCHANGED,
            controller_url=payload.controller_url if "controller_url" in fields else _UNCHANGED,
            controller_timeout_ms=payload.controller_timeout_ms if "controller_timeout_ms" in fields else _UNCHANGED,
        )
    except (RoundtableError, RoundtableConflict, RoundtableForbidden, RoundtableLocked, RoundtableUnavailable, RoundtableNotFound) as error:
        raise _fail(error) from error


@owner.post("/stop-all")
def stop_all_agents(payload: StopAllBody | None = None) -> dict[str, Any]:
    reason = payload.reason if payload is not None else None
    source = payload.source if payload is not None else "owner"
    requester = payload.requester if payload is not None else None
    try:
        return store().stop_all(reason=reason, source=source, requester=requester)
    except (RoundtableError, RoundtableNotFound, RoundtableConflict, RoundtableForbidden, RoundtableLocked, RoundtableUnavailable) as error:
        raise _fail(error) from error


@owner.post("/swarmlite/stop-all")
def controller_stop_all_agents(payload: StopAllBody | None = None) -> dict[str, Any]:
    reason = payload.reason if payload is not None else None
    source = payload.source if (payload is not None and payload.source != "owner") else "controller"
    requester = payload.requester if payload is not None else source
    stop_id = payload.stop_id if payload is not None else None
    stop_generation = payload.stop_generation if payload is not None else None
    controller_id = payload.controller_id if payload is not None else None
    revoke_seat_ids = payload.revoke_seat_ids if payload is not None else None
    try:
        return store().stop_all(
            reason=reason,
            source=source,
            requester=requester,
            stop_id=stop_id,
            stop_generation=stop_generation,
            controller_id=controller_id,
            revoke_seat_ids=revoke_seat_ids,
        )
    except (RoundtableError, RoundtableNotFound, RoundtableConflict, RoundtableForbidden, RoundtableLocked, RoundtableUnavailable) as error:
        raise _fail(error) from error


@owner.post("/resume-all")
def resume_all_agents() -> dict[str, Any]:
    try:
        return store().resume_all()
    except (RoundtableError, RoundtableNotFound, RoundtableConflict, RoundtableForbidden, RoundtableLocked, RoundtableUnavailable) as error:
        raise _fail(error) from error


@owner.get("/activity")
def list_activity(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    events = store().list_activity(limit=limit)
    return {"events": events, "count": len(events)}


@owner.post("/swarmlite/revoke")
def revoke_seat(payload: RevokeSeatBody) -> dict[str, Any]:
    try:
        return store().revoke_seat(
            seat_id=payload.seat_id,
            room_id=payload.room_id,
            slug=payload.slug,
            reason=payload.reason,
        )
    except (RoundtableError, RoundtableNotFound, RoundtableConflict) as error:
        raise _fail(error) from error


@owner.get("/rooms")
def list_rooms() -> dict:
    return {"rooms": store().list_rooms()}


@owner.post("/rooms", status_code=status.HTTP_201_CREATED)
def create_room(payload: RoomCreate) -> dict:
    try:
        return store().create_room(payload.name)
    except (RoundtableError, RoundtableNotFound) as error:
        raise _fail(error) from error


@owner.get("/rooms/{room_id}")
def get_room(room_id: str) -> dict:
    try:
        rt = store()
        return {**rt.get_room(room_id), "seats": rt.list_seats(room_id), "jobs": rt.recent_jobs(room_id)}
    except (RoundtableError, RoundtableNotFound) as error:
        raise _fail(error) from error


@owner.delete("/rooms/{room_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_room(room_id: str) -> Response:
    try:
        store().delete_room(room_id)
    except (RoundtableError, RoundtableNotFound) as error:
        raise _fail(error) from error
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@owner.get("/rooms/{room_id}/messages")
def list_messages(room_id: str, after: int = Query(default=0, ge=0), limit: int = Query(default=200, ge=1, le=500)) -> dict:
    try:
        return {"messages": store().list_messages(room_id, after, limit)}
    except (RoundtableError, RoundtableNotFound) as error:
        raise _fail(error) from error


@owner.post("/rooms/{room_id}/messages", status_code=status.HTTP_201_CREATED)
def post_message(room_id: str, payload: OwnerMessage) -> dict:
    try:
        return store().post_owner_message(room_id, payload.content, payload.sender_name)
    except (RoundtableError, RoundtableNotFound) as error:
        raise _fail(error) from error


@owner.post("/rooms/{room_id}/pause")
def pause_room(room_id: str, payload: PauseBody) -> dict:
    try:
        return store().set_paused(room_id, payload.paused)
    except (RoundtableError, RoundtableNotFound, RoundtableLocked) as error:
        raise _fail(error) from error


@owner.get("/rooms/{room_id}/seats")
def list_seats(room_id: str) -> dict:
    try:
        return {"seats": store().list_seats(room_id)}
    except (RoundtableError, RoundtableNotFound) as error:
        raise _fail(error) from error


@owner.post("/rooms/{room_id}/seats", status_code=status.HTTP_201_CREATED)
def create_seat(room_id: str, payload: SeatCreate) -> dict:
    try:
        return store().create_seat(
            room_id,
            payload.display_name,
            payload.slug,
            role=payload.role,
            requester=payload.requester,
            expires_at=payload.expires_at,
            ttl_seconds=payload.ttl_seconds,
            tool_limit_mode=payload.tool_limit_mode,
            allowed_tools=payload.allowed_tools,
        )
    except RoundtableError as error:
        if "already in this room" in str(error):
            raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
        raise _fail(error) from error
    except (RoundtableNotFound, RoundtableConflict, RoundtableForbidden, RoundtableLocked, RoundtableUnavailable) as error:
        raise _fail(error) from error


@owner.patch("/rooms/{room_id}/seats/{seat_id}")
def update_seat(room_id: str, seat_id: str, payload: SeatUpdate) -> dict:
    fields = payload.model_fields_set
    try:
        return store().update_seat(
            room_id,
            seat_id,
            enabled=payload.enabled if "enabled" in fields else _UNCHANGED,
            expires_at=payload.expires_at if "expires_at" in fields else _UNCHANGED,
            ttl_seconds=payload.ttl_seconds if "ttl_seconds" in fields else _UNCHANGED,
            tool_limit_mode=payload.tool_limit_mode if "tool_limit_mode" in fields else _UNCHANGED,
            allowed_tools=payload.allowed_tools if "allowed_tools" in fields else _UNCHANGED,
        )
    except (RoundtableError, RoundtableNotFound, RoundtableConflict, RoundtableForbidden, RoundtableLocked) as error:
        raise _fail(error) from error


@owner.post("/rooms/{room_id}/seats/{seat_id}/rotate")
def rotate_seat(room_id: str, seat_id: str) -> dict:
    try:
        return store().rotate_seat_key(room_id, seat_id)
    except (RoundtableError, RoundtableNotFound, RoundtableConflict) as error:
        raise _fail(error) from error


@owner.delete("/rooms/{room_id}/seats/{seat_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_seat(room_id: str, seat_id: str) -> Response:
    try:
        store().delete_seat(room_id, seat_id)
    except (RoundtableError, RoundtableNotFound) as error:
        raise _fail(error) from error
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# -- seats ------------------------------------------------------------------

seat_router = APIRouter(prefix="/seat")


@seat_router.get("/me")
def seat_me(seat: dict = Depends(require_seat)) -> dict:
    return {
        "seat": {
            "id": seat["id"],
            "slug": seat["slug"],
            "display_name": seat["display_name"],
            "kind": "agent",
            "role": seat.get("role", "agent"),
            "enabled": seat.get("enabled", True),
            "expires_at": seat.get("expires_at"),
            "tool_limit_mode": seat.get("tool_limit_mode", "off"),
            "allowed_tools": seat.get("allowed_tools", []),
        },
        "rooms": [{"id": seat["room_id"], "name": seat["room_name"], "role": seat.get("role", "agent")}],
    }


@seat_router.post("/tools/check")
def seat_check_tool(payload: ToolCheckBody, seat: dict = Depends(require_seat_key_only)) -> dict:
    try:
        return store().check_seat_tool(
            seat,
            payload.tool_name,
            payload.arguments_summary,
            expected_key_hash=seat.get("_key_hash"),
        )
    except (RoundtableError, RoundtableNotFound, RoundtableUnauthorized, RoundtableForbidden, RoundtableLocked) as error:
        raise _fail(error) from error


@seat_router.get("/messages")
def seat_messages(
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    seat: dict = Depends(require_seat_key_only),
) -> dict:
    try:
        return {
            "messages": store().seat_list_messages(
                seat["id"],
                after,
                limit,
                expected_key_hash=seat.get("_key_hash"),
            )
        }
    except (RoundtableError, RoundtableNotFound, RoundtableUnauthorized, RoundtableForbidden, RoundtableLocked) as error:
        raise _fail(error) from error


@seat_router.post("/messages", status_code=status.HTTP_201_CREATED)
def seat_post(payload: SeatMessage, seat: dict = Depends(require_seat_key_only)) -> dict:
    try:
        return store().seat_post_message(
            seat["id"],
            payload.content,
            payload.reply_to_id,
            expected_key_hash=seat.get("_key_hash"),
        )
    except (RoundtableError, RoundtableNotFound, RoundtableUnauthorized, RoundtableForbidden, RoundtableLocked) as error:
        raise _fail(error) from error


@seat_router.get("/jobs/next", response_model=None)
def next_job(request: Request, wait: int = Query(default=0, ge=0, le=LONG_POLL_MAX_SECONDS), seat: dict = Depends(require_seat_key_only)) -> Any:
    rt = store()
    deadline = time.monotonic() + wait
    shutdown = getattr(request.app.state, "desktop_shutdown", None)
    key_hash = seat.get("_key_hash")
    while True:
        if shutdown is not None and shutdown.is_set():
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        try:
            job = rt.claim_next(seat, expected_key_hash=key_hash)
        except (RoundtableUnauthorized, RoundtableForbidden, RoundtableLocked, RoundtableUnavailable) as error:
            raise _fail(error) from error
        if job is not None:
            return {"job": job}
        if time.monotonic() >= deadline:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        if shutdown is not None:
            shutdown.wait(LONG_POLL_STEP_SECONDS)
        else:
            time.sleep(LONG_POLL_STEP_SECONDS)


@seat_router.post("/jobs/{job_id}/heartbeat", response_model=None)
def job_heartbeat(job_id: str, payload: HeartbeatBody, seat: dict = Depends(require_seat_key_only)) -> Any:
    try:
        return {"job": store().heartbeat(seat, job_id, payload.claim_token, payload.note, expected_key_hash=seat.get("_key_hash"))}
    except JobConflict as error:
        return _conflict(error)
    except (RoundtableError, RoundtableNotFound, RoundtableUnauthorized, RoundtableForbidden, RoundtableLocked) as error:
        raise _fail(error) from error


@seat_router.post("/jobs/{job_id}/complete", response_model=None)
def job_complete(job_id: str, payload: CompleteBody, seat: dict = Depends(require_seat_key_only)) -> Any:
    try:
        return store().complete(seat, job_id, payload.claim_token, payload.content, expected_key_hash=seat.get("_key_hash"))
    except JobConflict as error:
        return _conflict(error)
    except (RoundtableError, RoundtableNotFound, RoundtableUnauthorized, RoundtableForbidden, RoundtableLocked) as error:
        raise _fail(error) from error


@seat_router.post("/jobs/{job_id}/fail", response_model=None)
def job_fail(job_id: str, payload: FailBody, seat: dict = Depends(require_seat_key_only)) -> Any:
    try:
        return {"job": store().fail(seat, job_id, payload.claim_token, payload.error, payload.retry, expected_key_hash=seat.get("_key_hash"))}
    except JobConflict as error:
        return _conflict(error)
    except (RoundtableError, RoundtableNotFound, RoundtableUnauthorized, RoundtableForbidden, RoundtableLocked) as error:
        raise _fail(error) from error


router.include_router(owner)
router.include_router(seat_router)
