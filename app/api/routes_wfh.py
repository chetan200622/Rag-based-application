"""Work From Home (WFH) REST API — reuses the exact same business logic as the MCP tools."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.security import get_current_user
from core.timeutil import parse_date
from db import wfh_workflow_service as wfh_svc
from db.models import User

router = APIRouter(prefix="/wfh", tags=["wfh"])


class SubmitWfhBody(BaseModel):
    start_date: str = Field(..., description="YYYY-MM-DD")
    end_date: Optional[str] = Field(default=None, description="YYYY-MM-DD (defaults to start_date)")
    request_type: str = Field(default="routine", description="routine | emergency | extended")
    reason: str = Field(default="", max_length=1000)


class DecisionWfhBody(BaseModel):
    remarks: str = Field(default="", max_length=1000)


class CancelWfhBody(BaseModel):
    reason: str = Field(default="", max_length=1000)


@router.get("/eligibility")
async def eligibility(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    request_type: str = Query("routine"),
    user: User = Depends(get_current_user),
) -> dict:
    try:
        sd = parse_date(start_date) if start_date else None
        ed = parse_date(end_date) if end_date else None
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    res = await wfh_svc.get_wfh_eligibility(user.id, start_date=sd, end_date=ed, request_type=request_type)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.get("/usage")
async def usage(
    week_of: Optional[str] = None,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        wd = parse_date(week_of) if week_of else None
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    res = await wfh_svc.get_wfh_usage(user.id, week_of=wd)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.get("/requests")
async def list_requests(
    scope: str = Query("mine", pattern="^(mine|approvals|team|all)$"),
    status: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        sd = parse_date(start_date) if start_date else None
        ed = parse_date(end_date) if end_date else None
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    res = await wfh_svc.get_wfh_requests(user.id, scope=scope, status=status, start_date=sd, end_date=ed)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.post("/requests")
async def create_request(body: SubmitWfhBody, user: User = Depends(get_current_user)) -> dict:
    try:
        sd = parse_date(body.start_date)
        ed = parse_date(body.end_date) if body.end_date else sd
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    if not sd:
        raise HTTPException(400, "start_date is required (YYYY-MM-DD).")
    res = await wfh_svc.submit_wfh_request(
        user.id, start_date=sd, end_date=ed, request_type=body.request_type, reason=body.reason
    )
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not submit WFH request."))
    return res


@router.post("/requests/{request_id}/approve")
async def approve_request(request_id: str, body: DecisionWfhBody, user: User = Depends(get_current_user)) -> dict:
    res = await wfh_svc.decide_wfh_request(
        user.id, request_id=request_id, decision="approve", remarks=body.remarks
    )
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not approve WFH request."))
    return res


@router.post("/requests/{request_id}/reject")
async def reject_request(request_id: str, body: DecisionWfhBody, user: User = Depends(get_current_user)) -> dict:
    res = await wfh_svc.decide_wfh_request(
        user.id, request_id=request_id, decision="reject", remarks=body.remarks
    )
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not reject WFH request."))
    return res


@router.post("/requests/{request_id}/cancel")
async def cancel_request(request_id: str, body: CancelWfhBody, user: User = Depends(get_current_user)) -> dict:
    res = await wfh_svc.cancel_wfh_request(user.id, request_id=request_id, reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not cancel WFH request."))
    return res
