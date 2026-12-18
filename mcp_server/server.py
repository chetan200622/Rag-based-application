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
from db import leave_repository as leaves
from db import leave_workflow_service as leave_wf
from db import task_repository as tasks
from db.user_repository import get_user_by_id, list_users, user_brief

mcp = FastMCP("enterprise-knowledge-copilot-tools")

# Tools that change data. The graph skips answer-verification for these (there
# is no document to "ground" a confirmation against) and never retries them.
WRITE_TOOLS = {
    "assign_task",
    "update_task",
    "apply_leave",
    "approve_leave",
    "reject_leave",
    "cancel_leave",
}


async def _actor(actor_id: Optional[str]):
    user = await get_user_by_id(actor_id) if actor_id else None
    if not user or not user.is_active:
        raise tasks.TaskError("I can't tell who you are - please sign in again.")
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
    days, status, assigned approver, and manager remarks). Omit `employee` for the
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
    """Retrieve the authenticated employee's assigned reporting manager (ID, name,
    department, designation, office). Returns unassigned if no manager is set.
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
    """Manager/HR tool (read-only): retrieve direct reporting employees (by
    manager_id) for managers, or active employees filtered by department/name for HR.
    Employees calling this tool are denied.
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
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Manager/HR tool (read-only): retrieve leave requests for the manager's direct
    reports or requests assigned to them (HR sees all). Supports `employee`, `status`,
    `leave_type`, and ISO date filters (`start_from`, `end_to`).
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
        )
    except (tasks.TaskError, leaves.LeaveError, ValueError) as exc:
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
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Assign a task and notify the people it is assigned to.

    - title: short task title (required)
    - assignees: list of people - names, employee ids (E1001) or emails. Use ["me"]
      for the current user. Omit when assigning to a department or everyone.
    - department: a department name, or "everyone" for the whole company (HR only).
    - description: extra detail, optional.
    - priority: low | medium | high | urgent
    - due_date: ISO date YYYY-MM-DD, optional.
    """
    try:
        actor = await _actor(actor_id)
        return await tasks.assign_tasks(
            actor,
            title=title,
            description=description,
            assignees=assignees or [],
            department=department,
            priority=priority,
            due_date=parse_date(due_date),
            via_chatbot=True,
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
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Change a task: mark it todo / in_progress / done, or change its priority,
    due date or assignee (creator/HR only).
    """
    try:
        actor = await _actor(actor_id)
        return await tasks.update_task(
            actor,
            int(task_id),
            status=status,
            priority=priority,
            due_date=parse_date(due_date),
            reassign_to=reassign_to,
        )
    except (tasks.TaskError, ValueError) as exc:
        return {"error": str(exc)}


@mcp.tool
async def list_employees(
    department: Optional[str] = None,
    office: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """List active employees in the company directory (basic directory fields only),
    optionally filtered by department or office.
    """
    try:
        actor = await _actor(actor_id)
    except tasks.TaskError as exc:
        return {"error": str(exc)}
    users = await list_users()
    if department:
        users = [u for u in users if u.department.lower() == department.strip().lower()]
    if office:
        users = [u for u in users if (u.office or "").lower() == office.strip().lower()]
    employees = []
    for u in users:
        item = {**user_brief(u), "designation": u.job_title, "office": u.office or None}
        if actor.role in ("hr", "manager"):
            item["email"] = u.email
        employees.append(item)
    return {"count": len(employees), "employees": employees}


@mcp.tool
async def web_search(query: str) -> Dict[str, Any]:
    """Public web search for general non-company information."""
    from ingestion.web_search import duckduckgo_search

    results = await duckduckgo_search(query)
    return {"query": query, "results": results}


if __name__ == "__main__":
    mcp.run()
