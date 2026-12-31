"""
FastMCP tool server.

Task tools wrap db/task_repository.py; HR & leave read tools wrap db/leave_repository.py.
Every personal/HR tool takes an `actor_id`: the authenticated user on whose behalf
the call is made. The MCP client injects it from the logged-in session and hides it
from the LLM, so the model can never impersonate someone else.

Phase 4 adds read-only HR and leave tools; leave write/approval tools remain in Phases 5-6.
"""
from typing import Any, Dict, List, Optional

from fastmcp import FastMCP

from core.timeutil import parse_date
from db import department_repository as depts
from db import leave_repository as leaves
from db import leave_workflow_service as leave_wf
from db import comp_off_service as co_svc
from db import consolidated_requests_service as cons_svc
from db import reimbursement_service as rmb_svc
from db import task_repository as tasks
from db import wfh_workflow_service as wfh_svc
from db import mcp_admin_service as admin_mcp
from db.user_repository import get_user_by_id, list_users, user_brief

mcp = FastMCP("enterprise-knowledge-copilot-tools")

# Tools that change data. The graph skips answer-verification for these (there
# is no document to "ground" a confirmation against) and never retries them.
LEAVE_WRITE_TOOLS = {
    "apply_leave",
    "record_admin_leave",
    "approve_leave",
    "reject_leave",
    "cancel_leave",
}
ADMIN_WRITE_TOOLS = {
    "create_department",
    "assign_department_hr",
    "update_employee_profile",
    "mark_notifications_read",
}
TASK_WRITE_TOOLS = {"assign_task", "update_task"}
WFH_WRITE_TOOLS = {"apply_wfh", "approve_wfh", "reject_wfh", "cancel_wfh"}
COMP_OFF_WRITE_TOOLS = {
    "submit_comp_off_claim",
    "approve_comp_off_claim",
    "reject_comp_off_claim",
    "cancel_comp_off_claim",
}
REIMBURSEMENT_WRITE_TOOLS = {
    "request_learning_approval",
    "submit_reimbursement",
    "approve_reimbursement",
    "reject_reimbursement",
    "cancel_reimbursement",
}
WRITE_TOOLS = TASK_WRITE_TOOLS | LEAVE_WRITE_TOOLS | ADMIN_WRITE_TOOLS | WFH_WRITE_TOOLS | COMP_OFF_WRITE_TOOLS | REIMBURSEMENT_WRITE_TOOLS


async def _actor(actor_id: Optional[str]):
    user = await get_user_by_id(actor_id) if actor_id else None
    if not user or not user.is_active or user.employment_status == "inactive":
        raise tasks.TaskError("I can't tell who you are - please sign in again.")
    if getattr(user, "must_change_password", False):
        raise tasks.TaskError("You must change your temporary password before using assistant tools.")
    return user


# --------------------------------------------------------------------------
# HR & Leave Read Tools (Phase 4, read-only)
# --------------------------------------------------------------------------


@mcp.tool
async def get_employee_profile(
    employee: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Retrieve an employee's profile. Omit `employee` (or use "me") for the
    authenticated user's full HR profile (employee ID, department, designation,
    office, joining date, employment type/status, probation status, remote
    compatibility, manager). Managers may view direct reports; HR may view anyone;
    employees querying another colleague receive only basic public directory fields.
    """
    try:
        actor = await _actor(actor_id)
        return await leaves.read_employee_profile(actor, employee=employee)
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_leave_balance(
    employee: Optional[str] = None,
    leave_type: Optional[str] = None,
    leave_year: Optional[int] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Retrieve actual leave balance records (EL, SL, CL) with remaining, reserved,
    and available days. Omit `employee` (or pass "me") for the signed-in user.
    Optional filters: `leave_type` (EL | SL | CL) and `leave_year` (e.g. 2027).
    Unauthorized requests for another employee's balance are denied server-side.
    """
    try:
        actor = await _actor(actor_id)
        yr = int(leave_year) if leave_year is not None else None
        return await leaves.read_leave_balances(
            actor, employee=employee, leave_type=leave_type, leave_year=yr
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_leave_requests(
    employee: Optional[str] = None,
    status: Optional[str] = None,
    leave_type: Optional[str] = None,
    start_from: Optional[str] = None,
    end_to: Optional[str] = None,
    request_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Retrieve leave application records (request ID, leave type, dates, working
    days, status, approval_stage, assigned approvers, current_reviewer_id/name/role,
    actionable_by_me, blocked state, and remarks). Omit `employee` for the
    signed-in user's own requests. Supports filters: `status` (pending | approved |
    rejected | cancelled), `leave_type` (EL | SL | CL | LWP), ISO date range
    (`start_from`, `end_to`), or `request_id` (e.g. "LV-27001").
    """
    try:
        actor = await _actor(actor_id)
        return await leaves.read_leave_requests(
            actor,
            employee=employee,
            status=status,
            leave_type=leave_type,
            start_from=parse_date(start_from),
            end_to=parse_date(end_to),
            request_id=request_id,
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_manager_details(actor_id: Optional[str] = None) -> Dict[str, Any]:
    """Retrieve the authenticated user's designated first-level approver or
    reporting manager (Employee -> Manager; Manager -> assigned Dept HR;
    Department HR -> HR Admin; HR Admin -> Record My Leave).
    """
    try:
        actor = await _actor(actor_id)
        return await leaves.read_manager_details(actor)
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_team_members(
    department: Optional[str] = None,
    employee: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Role-scoped roster read tool (read-only): Managers see direct reporting
    employees; Department HR sees employees in assigned departments; HR Admin
    sees active organization-wide employees. Employees calling this tool are denied.
    """
    try:
        actor = await _actor(actor_id)
        return await leaves.read_team_members(actor, department=department, employee=employee)
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_team_leave_requests(
    employee: Optional[str] = None,
    status: Optional[str] = None,
    leave_type: Optional[str] = None,
    start_from: Optional[str] = None,
    end_to: Optional[str] = None,
    actionable_only: bool = False,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Role-scoped leave queue read tool (read-only): Managers see direct reports'
    requests; Department HR sees requests in assigned departments; HR Admin sees
    organization-wide requests (including Dept HR and escalated Manager queues).
    Employees calling this tool are denied. Set `actionable_only=true` for items
    currently awaiting this caller's review.
    """
    try:
        actor = await _actor(actor_id)
        return await leaves.read_team_leave_requests(
            actor,
            employee=employee,
            status=status,
            leave_type=leave_type,
            start_from=parse_date(start_from),
            end_to=parse_date(end_to),
            actionable_only=bool(actionable_only),
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_departments(actor_id: Optional[str] = None) -> Dict[str, Any]:
    """Read-only department directory scoped by role: HR Admin sees all
    departments; Department HR sees only their assigned active departments;
    Managers and Employees see only their own department.
    """
    try:
        actor = await _actor(actor_id)
        rows = await depts.list_departments_scoped(actor)
        return {"count": len(rows), "departments": rows}
    except (tasks.TaskError, depts.OrgError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_notifications(
    unread_only: bool = False,
    limit: int = 20,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only inbox tool: retrieve the authenticated user's own notifications
    (leave submissions, stage approvals, rejections, cancellations, and task reminders).
    """
    try:
        actor = await _actor(actor_id)
        capped = min(max(int(limit), 1), 50)
        return await tasks.list_notifications(
            actor.id, unread_only=bool(unread_only), limit=capped
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_department_stats(
    department: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only department analytics: HR Admin gets organization-wide or specific
    department statistics; Department HR gets assigned department statistics only.
    Pass `department` as name/code/ID (or comma-separated names to compare).
    """
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.read_department_stats(actor, department=department)
    except (tasks.TaskError, depts.OrgError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_upcoming_holidays(
    year: Optional[int] = None,
    month: Optional[int] = None,
    office: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only holiday calendar tool (HR-12): returns common and office-specific
    holidays for the authenticated user's office (or specified office to compare).
    Does not invent holidays for unpublished years.
    """
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.read_upcoming_holidays(
            actor,
            year=int(year) if year is not None else None,
            month=int(month) if month is not None else None,
            office=office,
            start_date=parse_date(start_date),
            end_date=parse_date(end_date),
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_audit_logs(
    action: Optional[str] = None,
    actor_filter: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 25,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only audit history tool (strictly HR Admin only): returns redacted
    recent audit events filtered by action, actor, or date range (max 50 rows).
    """
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.read_audit_logs(
            actor,
            action=action,
            actor_filter=actor_filter,
            date_from=parse_date(date_from),
            date_to=parse_date(date_to),
            limit=limit,
        )
    except (tasks.TaskError, depts.OrgError, ValueError) as exc:
        return {"error": str(exc)}


# --------------------------------------------------------------------------
# Administrative & Notification Write Tools (Phase 1, confirmation-gated)
# --------------------------------------------------------------------------


@mcp.tool
async def create_department(
    department_name: str,
    code: str,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """HR Admin only: create a new department after explicit user confirmation."""
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.create_department_tx(
            actor, name=department_name, code=code, confirmation_id=confirmation_id
        )
    except (tasks.TaskError, depts.OrgError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def assign_department_hr(
    department_id: str,
    hr_user_id: str,
    confirmation_payload: Dict[str, Any],
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """HR Admin only: permanently assign an active `dept_hr` user to an unassigned department
    after explicit user confirmation.
    """
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.assign_department_hr_tx(
            actor,
            department_id=department_id,
            hr_user_id=hr_user_id,
            confirmation_payload=confirmation_payload,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, depts.OrgError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def update_employee_profile(
    target_user_id: str,
    updates: Dict[str, Any],
    confirmation_payload: Dict[str, Any],
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Authorized HR only: update allow-listed non-sensitive profile fields
    (`job_title`, `office`, `remote_compatible`) after explicit user confirmation.
    """
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.update_employee_profile_tx(
            actor,
            target_user_id=target_user_id,
            updates=updates,
            confirmation_payload=confirmation_payload,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def mark_notifications_read(
    notification_id: Optional[int] = None,
    mark_all: bool = False,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Mark one personal notification or all personal notifications as read
    after explicit user confirmation. Never touches other users' notifications.
    """
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.mark_notifications_read_tx(
            actor,
            notification_id=int(notification_id) if notification_id is not None else None,
            mark_all=bool(mark_all),
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


# --------------------------------------------------------------------------
# HR & Leave Write Tools (Phase 6, confirmation-gated)
# --------------------------------------------------------------------------


@mcp.tool
async def apply_leave(
    leave_type: str,
    start_date: str,
    end_date: Optional[str] = None,
    working_days: Optional[float] = None,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Submit a validated leave application for the authenticated employee.
    Requires explicit backend user confirmation (`confirmation_id`); never writes unconfirmed.
    """
    try:
        actor = await _actor(actor_id)
        s_d = parse_date(start_date)
        e_d = parse_date(end_date) if end_date else s_d
        if not s_d:
            raise leaves.LeaveError("A valid start_date is required.")
        wd = float(working_days) if working_days is not None else None
        return await leave_wf.apply_leave_tx(
            actor,
            leave_type=leave_type,
            start_date=s_d,
            end_date=e_d or s_d,
            working_days=wd,
            reason=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def record_admin_leave(
    leave_type: str,
    start_date: str,
    end_date: Optional[str] = None,
    working_days: Optional[float] = None,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """HR Admin tool (Record My Leave): directly validate and record HR Admin's own leave
    without self-approval, deducting paid balance and writing an audit log entry.
    Requires explicit backend user confirmation (`confirmation_id`).
    """
    try:
        actor = await _actor(actor_id)
        s_d = parse_date(start_date)
        e_d = parse_date(end_date) if end_date else s_d
        if not s_d:
            raise leaves.LeaveError("A valid start_date is required.")
        wd = float(working_days) if working_days is not None else None
        return await leave_wf.record_admin_leave_tx(
            actor,
            leave_type=leave_type,
            start_date=s_d,
            end_date=e_d or s_d,
            working_days=wd,
            reason=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def approve_leave(
    request_id: str,
    remarks: str = "",
    expected_stage: Optional[str] = None,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Manager/HR tool: approve an assigned leave request stage (or pending future cancellation).
    Requires explicit backend user confirmation and stage-level authorization.
    """
    try:
        actor = await _actor(actor_id)
        return await leave_wf.approve_leave_tx(
            actor,
            request_id=request_id,
            remarks=remarks,
            expected_stage=expected_stage,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def reject_leave(
    request_id: str,
    reason: str,
    expected_stage: Optional[str] = None,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Manager/HR tool: reject an assigned pending leave request with a required reason,
    releasing reserved paid leave without deducting remaining balance. Requires confirmation.
    """
    try:
        actor = await _actor(actor_id)
        return await leave_wf.reject_leave_tx(
            actor,
            request_id=request_id,
            reason=reason,
            expected_stage=expected_stage,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def cancel_leave(
    request_id: str,
    reason: str = "",
    expected_mode: Optional[str] = None,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Withdraw own pending leave request (releasing reservations) or request manager-approved
    cancellation for future approved leave (HR-01 §1.10). Requires confirmation.
    """
    try:
        actor = await _actor(actor_id)
        return await leave_wf.cancel_leave_tx(
            actor,
            request_id=request_id,
            reason=reason,
            expected_mode=expected_mode,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
        return {"error": str(exc)}


# --------------------------------------------------------------------------
# Work From Home (WFH) Read & Write Tools (Phase 2B)
# --------------------------------------------------------------------------


@mcp.tool
async def get_wfh_eligibility(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    request_type: str = "routine",
    employee: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Check deterministic WFH eligibility, office holidays, leave conflicts, and weekly limit (HR-02, HR-12)."""
    try:
        actor = await _actor(actor_id)
        return await wfh_svc.get_wfh_eligibility(
            actor.id,
            start_date=parse_date(start_date) if start_date else None,
            end_date=parse_date(end_date) if end_date else None,
            request_type=request_type,
            target_employee=employee,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_wfh_usage(
    week_of: Optional[str] = None,
    employee: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Return weekly (Monday-Sunday) WFH usage: limit (2), approved, pending, and remaining capacity."""
    try:
        actor = await _actor(actor_id)
        return await wfh_svc.get_wfh_usage(
            actor.id,
            week_of=parse_date(week_of) if week_of else None,
            target_employee=employee,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_wfh_requests(
    scope: str = "mine",
    status: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    employee: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """List personal, actionable approval, or authorized team/department WFH requests."""
    try:
        actor = await _actor(actor_id)
        return await wfh_svc.get_wfh_requests(
            actor.id,
            scope=scope,
            status=status,
            start_date=parse_date(start_date) if start_date else None,
            end_date=parse_date(end_date) if end_date else None,
            employee=employee,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def apply_wfh(
    start_date: str,
    end_date: Optional[str] = None,
    request_type: str = "routine",
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Submit a validated WFH request (routine, emergency, or extended) after explicit user confirmation."""
    try:
        actor = await _actor(actor_id)
        return await wfh_svc.apply_wfh_tx(
            actor.id,
            start_date=start_date,
            end_date=end_date,
            request_type=request_type,
            reason=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def approve_wfh(
    request_id: str,
    remarks: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Approve an authorized WFH request at its current stage after explicit user confirmation."""
    try:
        actor = await _actor(actor_id)
        return await wfh_svc.decide_wfh_tx(
            actor.id,
            action="approve_wfh",
            request_id=request_id,
            remarks=remarks,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def reject_wfh(
    request_id: str,
    reason: str,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Reject an authorized WFH request with a mandatory reason after explicit user confirmation."""
    try:
        actor = await _actor(actor_id)
        return await wfh_svc.decide_wfh_tx(
            actor.id,
            action="reject_wfh",
            request_id=request_id,
            remarks=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def cancel_wfh(
    request_id: str,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Withdraw a pending WFH request or cancel an approved future WFH request after confirmation."""
    try:
        actor = await _actor(actor_id)
        return await wfh_svc.cancel_wfh_tx(
            actor.id,
            request_id=request_id,
            reason=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


# --------------------------------------------------------------------------
# Compensatory Off (Comp-off) Read & Write Tools (Phase 2C)
# --------------------------------------------------------------------------


@mcp.tool
async def get_comp_off_balance(
    as_of: Optional[str] = None,
    employee: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Return Comp-off balance: earned, available, reserved, used, expired days, and per-credit expiry dates."""
    try:
        actor = await _actor(actor_id)
        return await co_svc.get_comp_off_balance(
            actor.id,
            as_of=parse_date(as_of) if as_of else None,
            target_employee=employee,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_comp_off_claims(
    scope: str = "mine",
    status: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """List personal, actionable approval, or authorized team Comp-off claims."""
    try:
        actor = await _actor(actor_id)
        return await co_svc.get_comp_off_claims(actor.id, scope=scope, status=status)
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def submit_comp_off_claim(
    work_date: str,
    hours_worked: float,
    authorization_ref: str,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Submit a Comp-off claim for authorized weekend/holiday work after explicit user confirmation."""
    try:
        actor = await _actor(actor_id)
        return await co_svc.submit_comp_off_claim_tx(
            actor.id,
            work_date=work_date,
            hours_worked=hours_worked,
            authorization_ref=authorization_ref,
            reason=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def approve_comp_off_claim(
    claim_id: str,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Approve an authorized Comp-off claim and credit earned days exactly once after confirmation."""
    try:
        actor = await _actor(actor_id)
        return await co_svc.decide_comp_off_tx(
            actor.id,
            action="approve_comp_off_claim",
            claim_id=claim_id,
            reason=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def reject_comp_off_claim(
    claim_id: str,
    reason: str,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Reject an authorized Comp-off claim with a mandatory reason after confirmation."""
    try:
        actor = await _actor(actor_id)
        return await co_svc.decide_comp_off_tx(
            actor.id,
            action="reject_comp_off_claim",
            claim_id=claim_id,
            reason=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def cancel_comp_off_claim(
    claim_id: str,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Withdraw a pending Comp-off claim after explicit confirmation."""
    try:
        actor = await _actor(actor_id)
        return await co_svc.cancel_comp_off_tx(
            actor.id,
            claim_id=claim_id,
            reason=reason,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


# --------------------------------------------------------------------------
# Common Reimbursement & Learning Allowance Tools (Phase 3A)
# --------------------------------------------------------------------------


@mcp.tool
async def get_allowance_balance(
    category: str = "learning",
    year: Optional[int] = None,
    employee: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Return annual learning allowance entitlement, reserved, utilized, and available amounts (INR)."""
    try:
        actor = await _actor(actor_id)
        return await rmb_svc.get_allowance_balance(actor.id, category=category, year=year, target_employee=employee)
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_reimbursement_requests(
    scope: str = "mine",
    status: Optional[str] = None,
    year: Optional[int] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """List personal, actionable approval, or org-wide (HR Admin) learning approvals and reimbursement claims."""
    try:
        actor = await _actor(actor_id)
        return await rmb_svc.get_reimbursement_requests(actor.id, scope=scope, status=status, year=year)
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def request_learning_approval(
    course_name: str,
    estimated_amount: str,
    provider: str = "",
    purpose: str = "",
    allowance_year: Optional[int] = None,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Submit a prior learning course approval request after explicit user confirmation."""
    try:
        actor = await _actor(actor_id)
        return await rmb_svc.request_learning_approval_tx(
            actor.id, course_name=course_name, estimated_amount=estimated_amount,
            provider=provider, purpose=purpose, allowance_year=allowance_year,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def submit_reimbursement(
    learning_approval_id: str,
    claimed_amount: str,
    expense_date: str,
    attachment_id: str,
    receipt_number: str = "",
    description: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Submit a learning reimbursement claim with an uploaded receipt ID after explicit user confirmation."""
    try:
        actor = await _actor(actor_id)
        return await rmb_svc.submit_reimbursement_tx(
            actor.id, learning_approval_id=learning_approval_id, claimed_amount=claimed_amount,
            expense_date=expense_date, attachment_id=attachment_id, receipt_number=receipt_number,
            description=description, confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def approve_reimbursement(
    request_id: str,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Approve a course approval (LRN-xxxxx) or reimbursement claim (RMB-xxxxx) after confirmation."""
    try:
        actor = await _actor(actor_id)
        return await rmb_svc.decide_reimbursement_tx(
            actor.id, action="approve_reimbursement", request_id=request_id,
            reason=reason, confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def reject_reimbursement(
    request_id: str,
    reason: str,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Reject a course approval (LRN-xxxxx) or reimbursement claim (RMB-xxxxx) with mandatory reason."""
    try:
        actor = await _actor(actor_id)
        return await rmb_svc.decide_reimbursement_tx(
            actor.id, action="reject_reimbursement", request_id=request_id,
            reason=reason, confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def cancel_reimbursement(
    request_id: str,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Cancel an eligible course approval (LRN-xxxxx) or pending reimbursement claim (RMB-xxxxx) after confirmation."""
    try:
        actor = await _actor(actor_id)
        return await rmb_svc.decide_reimbursement_tx(
            actor.id, action="cancel_reimbursement", request_id=request_id,
            reason=reason, confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def get_consolidated_requests(
    scope: str = "my_pending",
    categories: Optional[str] = None,
    decision: Optional[str] = None,
    date_range: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Retrieve consolidated requests & approval history across Leave, WFH, Comp-off, Learning & Reimbursements.

    - scope:
        * my_pending: authenticated user's own pending applications across all categories
        * my_submitted: all applications submitted by the authenticated user
        * my_approved_apps: applications submitted by the user that were approved
        * my_rejected_apps: applications submitted by the user that were rejected
        * awaiting_my_approval: ONLY pending items the caller can currently approve/reject
        * team_pending: pending requests within manager's team or Dept HR's assigned departments
        * decided_by_me: requests PERSONALLY approved/rejected by caller (actual actor IDs & timestamps; includes Stage-1 decisions; excludes HR Admin personal direct recordings)
    - categories: optional comma-separated subset (leave,wfh,comp_off,learning_approval,reimbursement)
    - decision: optional 'approved' | 'rejected' filter (used when scope='decided_by_me')
    - date_range: optional IST calendar window: today | yesterday | this_week | last_week | this_month | last_month | last_7_days | recent | last_30_days | this_year
    """
    try:
        actor = await _actor(actor_id)
        cat_list = [c.strip() for c in categories.split(",") if c.strip()] if categories else None
        sc = (scope or "my_pending").strip().lower()
        if sc == "pending_combined":
            mine = await cons_svc.fetch_consolidated_requests(
                actor.id, mode="my_pending", categories=cat_list, date_range=date_range
            )
            appr = await cons_svc.fetch_consolidated_requests(
                actor.id, mode="awaiting_my_approval", categories=cat_list, date_range=date_range
            )
            return {
                "scope": "pending_combined",
                "awaiting_my_approval": appr,
                "my_pending": mine,
                "total": int(appr.get("total", 0)) + int(mine.get("total", 0)),
            }
        return await cons_svc.fetch_consolidated_requests(
            actor.id, mode=sc, decision=decision, date_range=date_range, categories=cat_list
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


# --------------------------------------------------------------------------
# Existing Task, Directory & Web Search Tools
# --------------------------------------------------------------------------


@mcp.tool
async def assign_task(
    title: str,
    assignees: Optional[List[str]] = None,
    department: Optional[str] = None,
    description: str = "",
    priority: str = "medium",
    due_date: Optional[str] = None,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Assign a task and notify assignees after explicit user confirmation (`confirmation_id`)."""
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.assign_task_tx(
            actor,
            title=title,
            description=description,
            assignees=assignees or [],
            department=department,
            priority=priority,
            due_date=parse_date(due_date),
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def query_tasks(
    scope: str = "mine",
    assigned_to: Optional[str] = None,
    assigned_by: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    overdue: bool = False,
    due_from: Optional[str] = None,
    due_to: Optional[str] = None,
    created_from: Optional[str] = None,
    created_to: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Search tasks. All filters are optional and combined with AND.

    - scope: "mine" (assigned to the current user, default), "assigned_by_me"
      (tasks the current user handed out) or "all" (HR only).
    - assigned_to / assigned_by: a person's name, employee id, email or "me".
    - status: todo | in_progress | done
    - priority: low | medium | high | urgent
    - overdue: true for tasks past their due date and not done
    - due_from / due_to / created_from / created_to: ISO dates (inclusive).
    """
    try:
        actor = await _actor(actor_id)
        rows = await tasks.query_tasks(
            actor,
            scope=scope,
            assigned_to=assigned_to,
            assigned_by=assigned_by,
            status=status,
            priority=priority,
            overdue=bool(overdue),
            due_from=parse_date(due_from),
            due_to=parse_date(due_to),
            created_from=parse_date(created_from),
            created_to=parse_date(created_to),
        )
        return {"count": len(rows), "tasks": rows}
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def update_task(
    task_id: int,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    due_date: Optional[str] = None,
    reassign_to: Optional[str] = None,
    confirmation_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Update a task (status/priority/due date/assignee) after explicit user confirmation (`confirmation_id`)."""
    try:
        actor = await _actor(actor_id)
        return await admin_mcp.update_task_tx(
            actor,
            task_id=int(task_id),
            status=status,
            priority=priority,
            due_date=parse_date(due_date),
            reassign_to=reassign_to,
            confirmation_id=confirmation_id,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def list_employees(
    department: Optional[str] = None,
    office: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """List active employees in the company directory within the caller's authorized scope,
    optionally filtered by department or office.
    """
    try:
        actor = await _actor(actor_id)
    except tasks.TaskError as exc:
        return {"error": str(exc)}

    users = await list_users()
    if actor.role == "dept_hr":
        from db.department_repository import get_assigned_department_ids
        from db.session import get_session

        async with get_session() as session:
            allowed_depts = await get_assigned_department_ids(session, actor.id)
        users = [
            u for u in users if u.id == actor.id or (u.department_id and u.department_id in allowed_depts)
        ]
        if department:
            allowed_names = {u.department.strip().lower() for u in users if u.department_id in allowed_depts}
            if department.strip().lower() not in allowed_names:
                return {
                    "error": f"Unauthorized: Department '{department}' is not assigned to you.",
                    "unauthorized": True,
                }

    if department:
        users = [u for u in users if u.department.lower() == department.strip().lower()]
    if office:
        users = [u for u in users if (u.office or "").lower() == office.strip().lower()]
    employees = []
    for u in users:
        item = {**user_brief(u), "designation": u.job_title, "office": u.office or None}
        if actor.role in ("hr_admin", "dept_hr") or (actor.role == "manager" and u.manager_id == actor.employee_id):
            item["email"] = u.email
        employees.append(item)
    return {"count": len(employees), "employees": employees}


if __name__ == "__main__":
    mcp.run()
