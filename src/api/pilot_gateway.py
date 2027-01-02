"""Opt-in loopback gateway for the one-unit hello reservation.

Nothing here is active unless ``MATRIX_PILOT_TOKEN`` is set. Tenant and
workspace come from server settings. The logical run and idempotency key come
from headers of the authenticated caller, never from a submitted plan or task.
"""

from __future__ import annotations

import hmac
import os
import re
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.core.reservations import Conflict, Reservation

PROFILE = "hello-v1"
LOOPBACK = frozenset({"127.0.0.1", "::1"})
PREFIX = "/v1/pilot/"
GRANT = "/v1/budget/grant"
LABEL = re.compile(r"[A-Za-z0-9._:-]{1,128}")


class Attach(BaseModel):
    os_run: str


class TaskBody(BaseModel):
    task: dict


class Settle(BaseModel):
    task: dict
    tool_calls: int


def settings(env=None):
    """Return (token, database, tenant, workspace), or None when the pilot is off."""
    env = dict(os.environ if env is None else env)
    token = env.get("MATRIX_PILOT_TOKEN", "")
    if not token:
        return None
    if len(token) < 32:
        raise RuntimeError("MATRIX_PILOT_TOKEN must have at least 32 characters")
    values = []
    for name in ("MATRIX_PILOT_DB", "MATRIX_PILOT_TENANT", "MATRIX_PILOT_WORKSPACE"):
        value = env.get(name, "").strip()
        if not value:
            raise RuntimeError(f"{name} is required when MATRIX_PILOT_TOKEN is set")
        values.append(value)
    return token, Path(values[0]), values[1], values[2]


def _reservation(request: Request) -> Reservation:
    reservation = getattr(request.state, "reservation", None)
    if not isinstance(reservation, Reservation):
        raise HTTPException(status_code=403, detail="authenticated run required")
    return reservation


def _call(action):
    try:
        return action()
    except Conflict as exc:
        raise HTTPException(status_code=409, detail="reservation conflict") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="reservation unavailable") from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(
            status_code=422, detail="invalid reservation request"
        ) from exc


router = APIRouter(prefix=PREFIX + "reservation", tags=["Pilot"])


@router.get("")
def inspect(request: Request) -> dict:
    return _call(_reservation(request).inspect)


@router.post("/attach")
def attach(body: Attach, request: Request) -> dict:
    """Bind the reservation to the Matrix OS run, exactly once."""
    _call(lambda: _reservation(request).attach(body.os_run))
    return {"attached": True}


@router.post("/check")
def check(body: TaskBody, request: Request) -> dict:
    """Coordinator preflight, next to the policy authorization."""
    return {"binding_digest": _call(lambda: _reservation(request).check(body.task))}


@router.post("/claim")
def claim(body: TaskBody, request: Request) -> dict:
    """Worker admission immediately before its single invocation."""
    return {"claimed": _call(lambda: _reservation(request).claim(body.task)) is True}


@router.post("/settle")
def settle(body: Settle, request: Request) -> dict:
    """Reconcile confirmed terminal usage."""
    return _call(
        lambda: _reservation(request).settle(
            body.task, tool_calls=body.tool_calls, tokens=0
        )
    )


@router.post("/cancel")
def cancel(request: Request) -> dict:
    """Release an unclaimed unit. After a claim the outcome stays uncertain."""
    return {"receipt": _call(_reservation(request).cancel)}


def install(app: FastAPI, env=None) -> bool:
    """Attach the gateway when configured. Return whether it is active."""
    configured = settings(env)
    if configured is None:
        return False
    token, database, tenant, workspace = configured

    @app.middleware("http")
    async def trusted(request: Request, call_next):
        path = request.url.path
        pilot = path.startswith(PREFIX)
        profiles = request.headers.getlist("X-Matrix-Profile")
        if pilot or (path == GRANT and profiles):
            supplied = request.headers.get("Authorization", "")
            client = request.client.host if request.client else ""
            if client not in LOOPBACK or not hmac.compare_digest(
                supplied.encode(), f"Bearer {token}".encode()
            ):
                return JSONResponse(
                    {"detail": "pilot authentication required"}, status_code=401
                )
            if profiles != [PROFILE]:
                return JSONResponse(
                    {"detail": "unsupported budget profile"}, status_code=406
                )
            runs = request.headers.getlist("X-Matrix-Logical-Run")
            keys = request.headers.getlist("Idempotency-Key")
            if (
                len(runs) != 1
                or len(keys) != 1
                or not all(map(LABEL.fullmatch, runs + keys))
            ):
                return JSONResponse(
                    {"detail": "run and idempotency key required"}, status_code=400
                )
            request.state.reservation = Reservation(
                database, tenant, workspace, runs[0], keys[0]
            )
        return await call_next(request)

    app.include_router(router)
    return True
