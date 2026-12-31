"""Holiday-work authorization and Comp-off REST API."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.security import get_current_user
from core.timeutil import parse_date
from db import comp_off_service as co_svc
from db.models import User

router = APIRouter(prefix="/comp-off", tags=["comp-off"])


class AuthorizeHolidayWorkBody(BaseModel):
    employee: str = Field(..., description="Employee ID, email, or name")
    work_date: str = Field(..., description="YYYY-MM-DD")
    reason: str = Field(default="", max_length=1000)


class SubmitCompOffClaimBody(BaseModel):
    work_date: str = Field(..., description="YYYY-MM-DD")
    hours_worked: float = Field(..., gt=0, le=24)
    authorization_ref: str = Field(..., description="e.g. HWA-27001")
    reason: str = Field(default="", max_length=1000)


class DecisionCompOffBody(BaseModel):
    reason: str = Field(default="", max_length=1000)


@router.get("/balance")
async def balance(as_of: Optional[str] = None, user: User = Depends(get_current_user)) -> dict:
    try:
        ad = parse_date(as_of) if as_of else None
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    res = await co_svc.get_comp_off_balance(user.id, as_of=ad)
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.get("/authorizations")
async def list_auths(scope: str = Query("mine"), user: User = Depends(get_current_user)) -> dict:
    res = await co_svc.list_holiday_work_authorizations(user.id, scope=scope)
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.post("/authorizations")
async def create_auth(body: AuthorizeHolidayWorkBody, user: User = Depends(get_current_user)) -> dict:
    try:
        wd = parse_date(body.work_date)
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    if not wd:
        raise HTTPException(400, "work_date is required (YYYY-MM-DD).")
    res = await co_svc.authorize_holiday_work(user.id, employee_ref=body.employee, work_date=wd, reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not authorize holiday work."))
    return res


@router.get("/claims")
async def list_claims(
    scope: str = Query("mine", pattern="^(mine|approvals|team|all)$"),
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
) -> dict:
    res = await co_svc.get_comp_off_claims(user.id, scope=scope, status=status)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.post("/claims")
async def create_claim(body: SubmitCompOffClaimBody, user: User = Depends(get_current_user)) -> dict:
    try:
        wd = parse_date(body.work_date)
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    if not wd:
        raise HTTPException(400, "work_date is required (YYYY-MM-DD).")
    res = await co_svc.submit_comp_off_claim(
        user.id,
        work_date=wd,
        hours_worked=body.hours_worked,
        authorization_ref=body.authorization_ref,
        reason=body.reason,
    )
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not submit Comp-off claim."))
    return res


@router.post("/claims/{claim_id}/approve")
async def approve_claim(claim_id: str, body: DecisionCompOffBody, user: User = Depends(get_current_user)) -> dict:
    res = await co_svc.decide_comp_off_claim(user.id, claim_id=claim_id, decision="approve", reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not approve Comp-off claim."))
    return res


@router.post("/claims/{claim_id}/reject")
async def reject_claim(claim_id: str, body: DecisionCompOffBody, user: User = Depends(get_current_user)) -> dict:
    res = await co_svc.decide_comp_off_claim(user.id, claim_id=claim_id, decision="reject", reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not reject Comp-off claim."))
    return res


@router.post("/claims/{claim_id}/cancel")
async def cancel_claim(claim_id: str, body: DecisionCompOffBody, user: User = Depends(get_current_user)) -> dict:
    res = await co_svc.cancel_comp_off_claim(user.id, claim_id=claim_id, reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not cancel Comp-off claim."))
    return res
