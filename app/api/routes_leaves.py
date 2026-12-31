"""Authenticated Leave Management REST API (Phase 6 -> ready for Phase 7 UI).

All endpoints reuse the exact same RBAC read/write services in db/leave_repository.py
and db/leave_workflow_service.py that the FastMCP tools call.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from app.api.schemas import (
    LeaveApplyRequest,
    LeaveApproveRequest,
    LeaveCancelPreviewRequest,
    LeaveCancelRequest,
    LeaveDecisionPreviewRequest,
    LeaveRejectRequest,
)
from app.security import get_current_user, require_roles
from core.timeutil import parse_date
from db import leave_repository as read_repo
from db import leave_workflow_service as wf
from db.models import User

router = APIRouter(prefix="/leaves", tags=["leaves"])


def _handle_result(res: dict) -> dict:
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Unauthorized"))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.get("/profile")
async def get_my_profile(user: User = Depends(get_current_user)) -> dict:
    """Authorized employee profile + reporting manager details via existing read services."""
    prof = await read_repo.read_employee_profile(user)
    mgr = await read_repo.read_manager_details(user)
    return {
        "profile": prof.get("employee"),
        "pending_onboarding": bool((prof.get("employee") or {}).get("pending_onboarding")),
        "notice": prof.get("notice"),
        "manager": mgr.get("manager") if mgr.get("assigned") else None,
        "approval_note": mgr.get("approval_note") or "",
    }


@router.get("/team")
async def get_team(
    department: Optional[str] = None,
    employee: Optional[str] = None,
    user: User = Depends(require_roles("manager", "dept_hr", "hr_admin")),
) -> dict:
    """Direct reports (for managers) or active directory (for HR)."""
    res = await read_repo.read_team_members(user, department=department, employee=employee)
    return _handle_result(res)


@router.get("/confirmations/pending")
async def get_pending_confirmation(
    thread_id: str,
    user: User = Depends(get_current_user),
) -> dict:
    """Return active/latest single-use confirmation state bound to `(user.id, thread_id)`."""
    return await wf.get_thread_confirmation_state(user.id, thread_id)


@router.post("/preview/decision")
async def preview_decision(
    payload: LeaveDecisionPreviewRequest,
    user: User = Depends(require_roles("manager", "dept_hr", "hr_admin")),
) -> dict:
    res = await wf.prepare_leave_decision(
        user.id,
        action=payload.action,
        request_id=payload.request_id,
        remarks=payload.remarks,
    )
    return _handle_result(res)


@router.post("/preview/cancel")
async def preview_cancel(
    payload: LeaveCancelPreviewRequest,
    user: User = Depends(get_current_user),
) -> dict:
    res = await wf.prepare_leave_cancellation(
        user.id,
        request_id=payload.request_id,
        reason=payload.reason,
    )
    return _handle_result(res)


@router.get("/balances")
async def get_balances(
    employee: Optional[str] = None,
    leave_type: Optional[str] = None,
    leave_year: Optional[int] = None,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        res = await read_repo.read_leave_balances(
            user, employee=employee, leave_type=leave_type, leave_year=leave_year
        )
        return _handle_result(res)
    except read_repo.LeaveError as exc:
        raise HTTPException(400, str(exc))


@router.get("/requests")
async def get_requests(
    employee: Optional[str] = None,
    status: Optional[str] = None,
    leave_type: Optional[str] = None,
    start_from: Optional[str] = None,
    end_to: Optional[str] = None,
    request_id: Optional[str] = None,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        res = await read_repo.read_leave_requests(
            user,
            employee=employee,
            status=status,
            leave_type=leave_type,
            start_from=parse_date(start_from),
            end_to=parse_date(end_to),
            request_id=request_id,
        )
        return _handle_result(res)
    except (read_repo.LeaveError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@router.get("/team-requests")
async def get_team_requests(
    employee: Optional[str] = None,
    status: Optional[str] = None,
    leave_type: Optional[str] = None,
    start_from: Optional[str] = None,
    end_to: Optional[str] = None,
    actionable_only: bool = False,
    user: User = Depends(require_roles("manager", "dept_hr", "hr_admin")),
) -> dict:
    try:
        res = await read_repo.read_team_leave_requests(
            user,
            employee=employee,
            status=status,
            leave_type=leave_type,
            start_from=parse_date(start_from),
            end_to=parse_date(end_to),
            actionable_only=actionable_only,
        )
        return _handle_result(res)
    except (read_repo.LeaveError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@router.post("/admin-record")
async def admin_record_leave(
    payload: LeaveApplyRequest,
    user: User = Depends(require_roles("hr_admin")),
) -> dict:
    """Record My Leave: HR Admin direct leave recording with validation and audit logging (no self-approval)."""
    try:
        if not payload.confirmed:
            prep = await wf.prepare_admin_leave_recording(
                user.id,
                leave_type=payload.leave_type,
                start_date=payload.start_date,
                end_date=payload.end_date,
                requested_days=payload.working_days,
                reason=payload.reason,
            )
            return _handle_result(prep)

        s_d = parse_date(payload.start_date)
        e_d = parse_date(payload.end_date) if payload.end_date else s_d
        if not s_d:
            raise HTTPException(400, "Valid start_date is required.")
        res = await wf.record_admin_leave_tx(
            user,
            leave_type=payload.leave_type,
            start_date=s_d,
            end_date=e_d or s_d,
            working_days=payload.working_days,
            reason=payload.reason,
            confirmation_id=payload.confirmation_id,
            rest_confirmed=payload.confirmed and not payload.confirmation_id,
        )
        return _handle_result(res)
    except (read_repo.LeaveError, ValueError) as exc:
        msg = str(exc)
        raise HTTPException(403 if "Unauthorized" in msg else 400, msg)


@router.post("/requests")
async def submit_leave_request(
    payload: LeaveApplyRequest,
    user: User = Depends(get_current_user),
) -> dict:
    """Preview (`confirmed=false`) or submit (`confirmed=true`) a leave application."""
    try:
        if not payload.confirmed:
            prep = await wf.prepare_leave_application(
                user.id,
                leave_type=payload.leave_type,
                start_date=payload.start_date,
                end_date=payload.end_date,
                requested_days=payload.working_days,
                reason=payload.reason,
            )
            return _handle_result(prep)

        s_d = parse_date(payload.start_date)
        e_d = parse_date(payload.end_date) if payload.end_date else s_d
        if not s_d:
            raise HTTPException(400, "Valid start_date is required.")
        res = await wf.apply_leave_tx(
            user,
            leave_type=payload.leave_type,
            start_date=s_d,
            end_date=e_d or s_d,
            working_days=payload.working_days,
            reason=payload.reason,
            confirmation_id=payload.confirmation_id,
            rest_confirmed=payload.confirmed and not payload.confirmation_id,
        )
        return _handle_result(res)
    except (read_repo.LeaveError, ValueError) as exc:
        msg = str(exc)
        raise HTTPException(403 if "Unauthorized" in msg else 400, msg)


@router.post("/requests/{request_id}/approve")
async def approve_leave_request(
    request_id: str,
    payload: LeaveApproveRequest,
    user: User = Depends(get_current_user),
) -> dict:
    if not payload.confirmed:
        raise HTTPException(400, "Explicit confirmed=true intent is required to approve a leave request.")
    try:
        res = await wf.approve_leave_tx(
            user,
            request_id=request_id,
            remarks=payload.remarks,
            expected_stage=payload.expected_stage,
            confirmation_id=payload.confirmation_id,
            rest_confirmed=payload.confirmed and not payload.confirmation_id,
        )
        return _handle_result(res)
    except read_repo.LeaveError as exc:
        msg = str(exc)
        raise HTTPException(403 if "Unauthorized" in msg else 400, msg)


@router.post("/requests/{request_id}/reject")
async def reject_leave_request(
    request_id: str,
    payload: LeaveRejectRequest,
    user: User = Depends(get_current_user),
) -> dict:
    if not payload.confirmed:
        raise HTTPException(400, "Explicit confirmed=true intent is required to reject a leave request.")
    try:
        res = await wf.reject_leave_tx(
            user,
            request_id=request_id,
            reason=payload.reason,
            expected_stage=payload.expected_stage,
            confirmation_id=payload.confirmation_id,
            rest_confirmed=payload.confirmed and not payload.confirmation_id,
        )
        return _handle_result(res)
    except read_repo.LeaveError as exc:
        msg = str(exc)
        raise HTTPException(403 if "Unauthorized" in msg else 400, msg)


@router.post("/requests/{request_id}/cancel")
async def cancel_leave_request(
    request_id: str,
    payload: LeaveCancelRequest,
    user: User = Depends(get_current_user),
) -> dict:
    if not payload.confirmed:
        raise HTTPException(400, "Explicit confirmed=true intent is required to cancel a leave request.")
    try:
        res = await wf.cancel_leave_tx(
            user,
            request_id=request_id,
            reason=payload.reason,
            expected_mode=payload.expected_mode,
            confirmation_id=payload.confirmation_id,
            rest_confirmed=payload.confirmed and not payload.confirmation_id,
        )
        return _handle_result(res)
    except read_repo.LeaveError as exc:
        msg = str(exc)
        raise HTTPException(403 if "Unauthorized" in msg else 400, msg)
