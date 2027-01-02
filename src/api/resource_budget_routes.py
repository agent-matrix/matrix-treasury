"""Resource grants and opt-in hello reservations."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from src.core.reservations import Conflict, Reservation
from src.core.resource_budget import grant_budget

router = APIRouter(prefix="/v1", tags=["Resource Budget"])


class BudgetGrantRequest(BaseModel):
    plan: dict


@router.post("/budget/grant")
def budget_grant(req: BudgetGrantRequest, request: Request) -> dict:
    profiles = request.headers.getlist("X-Matrix-Profile")
    try:
        if not profiles:
            return grant_budget(req.plan)
        if profiles != ["hello-v1"]:
            raise HTTPException(status_code=406, detail="unsupported budget profile")
        reservation = getattr(request.state, "reservation", None)
        if not isinstance(reservation, Reservation):
            raise HTTPException(status_code=403, detail="authenticated run required")
        return reservation.grant(req.plan)
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="reservation unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
