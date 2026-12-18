"""Directory (for picking assignees) and HR user management / onboarding."""
from fastapi import APIRouter, Depends, HTTPException

from app.api.schemas import CreateUserRequest, OnboardEmployeeRequest, UpdateUserRequest
from app.security import get_current_user, hash_password, is_initial_hr_admin, require_roles, user_public
from core.timeutil import parse_date
from db.leave_repository import LeaveError, onboard_employee
from db.models import User
from db.user_repository import (
    create_user,
    derive_probation_status,
    get_user_by_id,
    list_users,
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
)


@router.get("")
async def directory(user: User = Depends(get_current_user)) -> list:
    """Everyone active; handy for the assignee picker. Employees get a trimmed
    view (no email or private HR profile fields) so the directory isn't a
    contact/HR-harvesting tool."""
    rows = await list_users(include_inactive=user.role == "hr")
    out = []
    for u in rows:
        item = user_public(u)
        if user.role == "employee" and u.id != user.id:
            for field in _EMPLOYEE_PRIVATE_FIELDS:
                item.pop(field, None)
        out.append(item)
    return out


@router.post("")
async def add_user(payload: CreateUserRequest, me: User = Depends(require_roles("hr"))) -> dict:
    if payload.role == "hr" and not is_initial_hr_admin(me):
        raise HTTPException(403, "Only the initial HR Admin can create additional HR accounts.")
    try:
        jdate = parse_date(payload.joining_date)
        u = await create_user(
            name=payload.name,
            email=payload.email,
            password_hash=hash_password(payload.password),
            role=payload.role,
            department=payload.department,
            job_title=payload.job_title,
            manager_id=payload.manager_id,
            office=payload.office,
            employment_type=payload.employment_type,
            employment_status=payload.employment_status,
            probation_status=derive_probation_status(payload.employment_type, payload.employment_status),
            joining_date=jdate,
            remote_compatible=payload.remote_compatible,
            actor_user_id=me.id,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return user_public(u)


@router.patch("/{user_id}")
async def edit_user(user_id: str, payload: UpdateUserRequest, me: User = Depends(require_roles("hr"))) -> dict:
    target = await get_user_by_id(user_id)
    if not target:
        raise HTTPException(404, "User not found")

    if user_id == me.id and (
        payload.role not in (None, "hr")
        or payload.is_active is False
        or payload.employment_status == "inactive"
    ):
        raise HTTPException(400, "You can't demote or deactivate your own account.")

    if is_initial_hr_admin(target) and (
        payload.role not in (None, "hr")
        or payload.is_active is False
        or payload.employment_status == "inactive"
    ):
        raise HTTPException(403, "The initial HR Admin account cannot be demoted or deactivated.")

    if not is_initial_hr_admin(me):
        if payload.role == "hr" and target.role != "hr":
            raise HTTPException(403, "Only the initial HR Admin can promote users to the HR role.")
        if target.role == "hr" and target.id != me.id:
            modifies_role = payload.role is not None and payload.role != "hr"
            modifies_active = (
                payload.is_active is False
                or payload.employment_status == "inactive"
                or (payload.is_active is True and not target.is_active)
            )
            if modifies_role or modifies_active:
                raise HTTPException(
                    403,
                    "Only the initial HR Admin can modify another HR account's role or activation status.",
                )

    data = payload.model_dump(exclude_none=True)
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


@router.post("/{user_id}/onboard")
async def onboard_user(
    user_id: str,
    payload: OnboardEmployeeRequest,
    me: User = Depends(require_roles("hr")),
) -> dict:
    """HR-only endpoint to complete employee onboarding and initialize leave balances."""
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
