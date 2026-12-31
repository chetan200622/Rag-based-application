"""Department management & organization-level audit REST endpoints (HR Admin + scoped Dept HR)."""
from fastapi import APIRouter, Depends, HTTPException

from app.api.schemas import AssignDepartmentHRRequest, CreateDepartmentRequest
from app.security import get_current_user, require_roles, user_public
from db import department_repository as dept_repo
from db.models import User

router = APIRouter(prefix="/departments", tags=["departments"])


def _http_err(exc: dept_repo.OrgError) -> HTTPException:
    if exc.details:
        return HTTPException(exc.status_code, {"message": str(exc), **exc.details})
    return HTTPException(exc.status_code, str(exc))


@router.get("")
async def list_departments(user: User = Depends(get_current_user)) -> dict:
    """List departments within caller's authorization scope."""
    depts = await dept_repo.list_departments_scoped(user)
    return {"count": len(depts), "departments": depts}


@router.post("")
async def create_department(
    payload: CreateDepartmentRequest,
    me: User = Depends(require_roles("hr_admin")),
) -> dict:
    try:
        return await dept_repo.create_department(
            me,
            code=payload.code,
            name=payload.name,
            hr_user_id=payload.hr_user_id,
        )
    except dept_repo.OrgError as exc:
        raise _http_err(exc)


@router.post("/{department_id}/assign-hr")
async def assign_hr(
    department_id: str,
    payload: AssignDepartmentHRRequest,
    me: User = Depends(require_roles("hr_admin")),
) -> dict:
    try:
        return await dept_repo.assign_department_hr(
            me,
            department_id,
            hr_user_id=payload.hr_user_id,
        )
    except dept_repo.OrgError as exc:
        raise _http_err(exc)


@router.get("/{department_id}/stats")
async def department_stats(
    department_id: str,
    me: User = Depends(require_roles("hr_admin", "dept_hr")),
) -> dict:
    try:
        return await dept_repo.get_department_stats_scoped(me, department_id)
    except dept_repo.OrgError as exc:
        raise _http_err(exc)


@router.get("/{department_id}/managers")
async def department_managers(
    department_id: str,
    me: User = Depends(require_roles("hr_admin", "dept_hr")),
) -> dict:
    """Return ONLY active `manager` users in the department (never HR Admin / Dept HR)."""
    try:
        rows = await dept_repo.list_department_users_scoped(
            me, department_id, role_filter="manager", include_inactive=False
        )
        return {"count": len(rows), "managers": [user_public(u) for u in rows]}
    except dept_repo.OrgError as exc:
        raise _http_err(exc)


@router.get("/{department_id}/employees")
async def department_employees(
    department_id: str,
    include_inactive: bool = False,
    me: User = Depends(require_roles("hr_admin", "dept_hr")),
) -> dict:
    try:
        rows = await dept_repo.list_department_users_scoped(
            me, department_id, include_inactive=include_inactive
        )
        return {"count": len(rows), "employees": [user_public(u) for u in rows]}
    except dept_repo.OrgError as exc:
        raise _http_err(exc)
