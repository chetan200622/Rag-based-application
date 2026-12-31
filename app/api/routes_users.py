"""Scoped directory, organizational onboarding, password resets, activation/deactivation, and audit logs."""
from fastapi import APIRouter, Depends, HTTPException

from app.api.schemas import (
    CreateUserRequest,
    DeactivateUserRequest,
    OnboardEmployeeRequest,
    ReactivateUserRequest,
    UpdateUserRequest,
)
from app.security import (
    generate_temporary_password,
    get_current_user,
    hash_password,
    require_roles,
    user_public,
)
from core.timeutil import parse_date
from db import department_repository as dept_repo
from db.leave_repository import LeaveError, onboard_employee
from db.models import User
from db.session import get_session
from db.user_repository import (
    get_user_by_id,
    list_users,
    reset_user_password,
    update_user,
)

router = APIRouter(prefix="/users", tags=["users"])

_EMPLOYEE_PRIVATE_FIELDS = (
    "email",
    "joining_date",
    "employment_type",
    "employment_status",
    "probation_status",
    "manager_id",
    "must_change_password",
    "password_changed_at",
)


def _org_http_err(exc: dept_repo.OrgError) -> HTTPException:
    if exc.details:
        return HTTPException(exc.status_code, {"message": str(exc), **exc.details})
    return HTTPException(exc.status_code, str(exc))


@router.get("/audit-logs")
async def audit_logs(limit: int = 100, me: User = Depends(require_roles("hr_admin"))) -> dict:
    try:
        items = await dept_repo.list_audit_logs_scoped(me, limit=limit)
        return {"count": len(items), "audit_logs": items}
    except dept_repo.OrgError as exc:
        raise _org_http_err(exc)


@router.get("")
async def directory(user: User = Depends(get_current_user)) -> list:
    """Role- and department-scoped directory."""
    rows = await list_users(include_inactive=(user.role == "hr_admin"))
    assigned_depts: set = set()
    dept_hr_ids = {u.id for u in rows if u.role == "dept_hr"}
    assigned_map = {}

    async with get_session() as session:
        if user.role == "dept_hr":
            assigned_depts = await dept_repo.get_assigned_department_ids(session, user.id)
        if user.role in ("hr_admin", "dept_hr") and dept_hr_ids:
            assigned_map = await dept_repo.get_assigned_departments_map(session, dept_hr_ids)

    out = []
    for u in rows:
        if user.role == "hr_admin":
            out.append(user_public(u, assigned_departments=assigned_map.get(u.id) if u.role == "dept_hr" else None))
        elif user.role == "dept_hr":
            if u.id == user.id or (u.department_id and u.department_id in assigned_depts):
                out.append(user_public(u, assigned_departments=assigned_map.get(u.id) if u.role == "dept_hr" else None))
        elif user.role == "manager":
            item = user_public(u)
            is_self_or_report = u.id == user.id or u.manager_id == user.employee_id
            if not is_self_or_report:
                for field in _EMPLOYEE_PRIVATE_FIELDS:
                    item.pop(field, None)
            out.append(item)
        else:
            item = user_public(u)
            if u.id != user.id:
                for field in _EMPLOYEE_PRIVATE_FIELDS:
                    item.pop(field, None)
            out.append(item)
    return out


@router.post("")
async def add_user(
    payload: CreateUserRequest,
    me: User = Depends(require_roles("hr_admin", "dept_hr")),
) -> dict:
    """Create Dept HR (hr_admin only), Manager, or Employee with unique temporary password & leave balances."""
    try:
        jdate = parse_date(payload.joining_date)
        if not jdate:
            raise ValueError("A valid joining_date (YYYY-MM-DD) is required.")
        custom = (
            {k: v.model_dump() for k, v in payload.balances.items()}
            if payload.balances is not None
            else None
        )
        temp_pw = generate_temporary_password()
        res = await dept_repo.create_organization_account(
            me,
            name=payload.name,
            employee_id=payload.employee_id,
            email=payload.email,
            role=payload.role,
            joining_date=jdate,
            temp_password=temp_pw,
            password_hash=hash_password(temp_pw),
            department_id=payload.department_id,
            department_ids=payload.department_ids,
            manager_id=payload.manager_id,
            job_title=payload.job_title,
            office=payload.office,
            employment_type=payload.employment_type,
            employment_status=payload.employment_status,
            probation_status=payload.probation_status,
            remote_compatible=payload.remote_compatible,
            leave_year=payload.leave_year,
            custom_balances=custom,
        )
        return {
            "user": user_public(res["user"], assigned_departments=res.get("assigned_departments")),
            "temporary_password": res["temporary_password"],
            "balances": res["balances"],
        }
    except dept_repo.OrgError as exc:
        raise _org_http_err(exc)
    except (LeaveError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@router.patch("/{user_id}")
async def edit_user(
    user_id: str,
    payload: UpdateUserRequest,
    me: User = Depends(require_roles("hr_admin", "dept_hr")),
) -> dict:
    """Update non-structural profile attributes within authorized scope. Fixed assignments cannot be mutated."""
    target = await get_user_by_id(user_id)
    if not target:
        raise HTTPException(404, "User not found")

    if me.role == "dept_hr":
        if target.role not in ("manager", "employee"):
            raise HTTPException(403, "Unauthorized: Department HR can only manage managers and employees in assigned departments.")
        async with get_session() as session:
            assigned_depts = await dept_repo.get_assigned_department_ids(session, me.id)
        if not target.department_id or target.department_id not in assigned_depts:
            raise HTTPException(403, "Unauthorized: user is outside your assigned departments.")

    if payload.role is not None and payload.role != target.role:
        raise HTTPException(400, "User role is fixed after creation and cannot be changed.")
    if payload.department_id is not None and payload.department_id != target.department_id:
        raise HTTPException(400, "Department assignment is fixed after creation.")
    if payload.department is not None and payload.department != target.department:
        raise HTTPException(400, "Department assignment is fixed after creation.")
    if payload.manager_id is not None and payload.manager_id != target.manager_id:
        raise HTTPException(400, "Reporting manager assignment is fixed after creation.")
    if payload.is_active is not None or payload.employment_status == "inactive":
        raise HTTPException(
            400,
            "Use the HR Admin deactivation/activation endpoints for account lifecycle changes.",
        )

    data = payload.model_dump(exclude_none=True)
    for fixed_key in ("role", "department_id", "department", "manager_id", "is_active"):
        data.pop(fixed_key, None)
    if "joining_date" in data:
        try:
            data["joining_date"] = parse_date(data["joining_date"])
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    try:
        u = await update_user(user_id, actor_user_id=me.id, **data)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not u:
        raise HTTPException(404, "User not found")
    return user_public(u)


@router.post("/{user_id}/reset-password")
async def reset_password(
    user_id: str,
    me: User = Depends(require_roles("hr_admin", "dept_hr")),
) -> dict:
    """Issue a new unique temporary password and require mandatory change on next login."""
    temp_pw = generate_temporary_password()
    try:
        updated = await reset_user_password(
            me,
            user_id,
            temp_password=temp_pw,
            hash_fn=hash_password,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"user": user_public(updated), "temporary_password": temp_pw}


@router.post("/{user_id}/deactivate")
async def deactivate_user(
    user_id: str,
    payload: DeactivateUserRequest,
    me: User = Depends(require_roles("hr_admin")),
) -> dict:
    try:
        res = await dept_repo.deactivate_account(
            me,
            user_id,
            emergency_suspend=payload.emergency_suspend,
            reason=payload.reason,
        )
        return {
            "user": user_public(res["user"]),
            "emergency_suspended": res["emergency_suspended"],
            "blocked_workflows": res["blocked_workflows"],
        }
    except dept_repo.OrgError as exc:
        raise _org_http_err(exc)


@router.post("/{user_id}/activate")
async def reactivate_user(
    user_id: str,
    payload: ReactivateUserRequest,
    me: User = Depends(require_roles("hr_admin")),
) -> dict:
    try:
        u = await dept_repo.reactivate_account(
            me,
            user_id,
            employment_status=payload.employment_status,
        )
        return {"user": user_public(u)}
    except dept_repo.OrgError as exc:
        raise _org_http_err(exc)


@router.post("/{user_id}/onboard")
async def onboard_user(
    user_id: str,
    payload: OnboardEmployeeRequest,
    me: User = Depends(require_roles("hr_admin", "dept_hr")),
) -> dict:
    """Scoped onboarding completion for pending_onboarding accounts (transitional support)."""
    try:
        jdate = parse_date(payload.joining_date)
        if not jdate:
            raise ValueError("joining_date is required")
        custom = (
            {k: v.model_dump() for k, v in payload.balances.items()}
            if payload.balances is not None
            else None
        )
        return await onboard_employee(
            me,
            user_id,
            joining_date=jdate,
            employment_type=payload.employment_type,
            employment_status=payload.employment_status,
            probation_status=payload.probation_status,
            manager_id=payload.manager_id,
            department=payload.department,
            job_title=payload.job_title,
            office=payload.office,
            remote_compatible=payload.remote_compatible,
            leave_year=payload.leave_year,
            custom_balances=custom,
        )
    except (LeaveError, ValueError) as exc:
        msg = str(exc)
        code = 403 if ("Unauthorized" in msg or "initial HR Admin" in msg) else 400
        raise HTTPException(code, msg)
