"""Department management, fixed organizational setup, scoped creation, and deactivation controls."""
from datetime import date
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.timeutil import parse_date
from db.leave_repository import LeaveError, initialize_leave_balances_in_session, serialize_balance
from db.models import (
    AuditLog,
    Department,
    EMPLOYMENT_STATUSES,
    EMPLOYMENT_TYPES,
    LeaveRequest,
    User,
)
from db.session import get_session
from db.user_repository import _audit_val, _is_initial_admin_email, derive_probation_status


class OrgError(Exception):
    """Organizational, authorization, or dependency error."""

    def __init__(self, message: str, *, status_code: int = 400, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details or {}


async def get_assigned_department_ids(session: AsyncSession, hr_user_id: str) -> Set[str]:
    rows = (
        await session.execute(
            select(Department.id).where(
                Department.hr_user_id == hr_user_id,
                Department.is_active.is_(True),
            )
        )
    ).scalars().all()
    return set(rows)


async def get_assigned_departments_map(
    session: AsyncSession, hr_user_ids: Set[str]
) -> Dict[str, List[Dict[str, Any]]]:
    if not hr_user_ids:
        return {}
    rows = (
        await session.execute(
            select(Department)
            .where(Department.hr_user_id.in_(hr_user_ids), Department.is_active.is_(True))
            .order_by(Department.name)
        )
    ).scalars().all()
    out: Dict[str, List[Dict[str, Any]]] = {}
    for d in rows:
        if d.hr_user_id:
            out.setdefault(d.hr_user_id, []).append(
                {"id": d.id, "code": d.code, "name": d.name, "is_active": d.is_active}
            )
    return out


def _serialize_department(
    dept: Department,
    *,
    hr_user: Optional[User] = None,
    manager_count: int = 0,
    employee_count: int = 0,
) -> Dict[str, Any]:
    operational = bool(dept.is_active and hr_user is not None and hr_user.is_active)
    return {
        "id": dept.id,
        "code": dept.code,
        "name": dept.name,
        "is_active": dept.is_active,
        "operational": operational,
        "hr_user_id": dept.hr_user_id,
        "hr_user": (
            {
                "id": hr_user.id,
                "employee_id": hr_user.employee_id,
                "name": hr_user.name,
                "email": hr_user.email,
                "is_active": hr_user.is_active,
            }
            if hr_user
            else None
        ),
        "manager_count": manager_count,
        "employee_count": employee_count,
        "created_by": dept.created_by,
        "created_at": dept.created_at.isoformat() if dept.created_at else None,
    }


async def create_department(
    actor: User,
    *,
    code: str,
    name: str,
    hr_user_id: Optional[str] = None,
) -> Dict[str, Any]:
    if actor.role != "hr_admin":
        raise OrgError("Unauthorized: only HR Admin can create departments.", status_code=403)
    clean_name = (name or "").strip()
    clean_code = (code or "").strip().upper()
    if not clean_name or len(clean_name) < 2:
        raise OrgError("Department name must be at least 2 characters.")
    if not clean_code or len(clean_code) < 2:
        raise OrgError("Department code must be at least 2 characters.")

    async with get_session() as session:
        dup_name = (
            await session.execute(
                select(Department.id).where(func.lower(Department.name) == clean_name.lower())
            )
        ).scalar_one_or_none()
        if dup_name:
            raise OrgError(f"A department named '{clean_name}' already exists.")

        dup_code = (
            await session.execute(
                select(Department.id).where(func.lower(Department.code) == clean_code.lower())
            )
        ).scalar_one_or_none()
        if dup_code:
            raise OrgError(f"A department with code '{clean_code}' already exists.")

        hr_row: Optional[User] = None
        if hr_user_id and hr_user_id.strip():
            hr_row = await session.get(User, hr_user_id.strip())
            if not hr_row or not hr_row.is_active or hr_row.employment_status == "inactive":
                raise OrgError("Assigned Department HR user not found or inactive.")
            if hr_row.role != "dept_hr":
                raise OrgError("Only users with the Department HR (`dept_hr`) role can be assigned to manage a department.")

        dept = Department(
            code=clean_code,
            name=clean_name,
            hr_user_id=hr_row.id if hr_row else None,
            is_active=True,
            created_by=actor.id,
        )
        session.add(dept)
        await session.flush()

        session.add(
            AuditLog(
                actor_user_id=actor.id,
                target_user_id=hr_row.id if hr_row else None,
                target_department_id=dept.id,
                entity_type="department",
                entity_id=dept.id,
                action="department_created",
                changes={
                    "code": {"before": None, "after": dept.code},
                    "name": {"before": None, "after": dept.name},
                    "hr_user_id": {"before": None, "after": dept.hr_user_id},
                },
            )
        )
        await session.flush()
        return _serialize_department(dept, hr_user=hr_row)


async def assign_department_hr(
    actor: User,
    department_id: str,
    *,
    hr_user_id: str,
) -> Dict[str, Any]:
    if actor.role != "hr_admin":
        raise OrgError("Unauthorized: only HR Admin can assign Department HR.", status_code=403)
    if not hr_user_id or not hr_user_id.strip():
        raise OrgError("hr_user_id is required.")

    async with get_session() as session:
        dept = (
            await session.execute(
                select(Department).where(Department.id == department_id).with_for_update()
            )
        ).scalar_one_or_none()
        if not dept or not dept.is_active:
            raise OrgError("Department not found or inactive.", status_code=404)

        if dept.hr_user_id is not None:
            raise OrgError(
                "Department HR assignment is already finalized for this department and cannot be changed routinely."
            )

        hr_row = await session.get(User, hr_user_id.strip())
        if not hr_row or not hr_row.is_active or hr_row.employment_status == "inactive":
            raise OrgError("Selected Department HR user was not found or is inactive.")
        if hr_row.role != "dept_hr":
            raise OrgError(
                "Only users with the Department HR (`dept_hr`) role can be assigned as a department's primary HR."
            )

        dept.hr_user_id = hr_row.id
        session.add(
            AuditLog(
                actor_user_id=actor.id,
                target_user_id=hr_row.id,
                target_department_id=dept.id,
                entity_type="department",
                entity_id=dept.id,
                action="department_hr_assigned",
                changes={"hr_user_id": {"before": None, "after": hr_row.id}},
            )
        )
        await session.flush()

        mgr_cnt = (
            await session.execute(
                select(func.count(User.id)).where(
                    User.department_id == dept.id, User.role == "manager", User.is_active.is_(True)
                )
            )
        ).scalar_one()
        emp_cnt = (
            await session.execute(
                select(func.count(User.id)).where(
                    User.department_id == dept.id, User.role == "employee", User.is_active.is_(True)
                )
            )
        ).scalar_one()
        return _serialize_department(dept, hr_user=hr_row, manager_count=mgr_cnt, employee_count=emp_cnt)


async def list_departments_scoped(actor: User) -> List[Dict[str, Any]]:
    async with get_session() as session:
        stmt = select(Department).order_by(Department.name)
        if actor.role == "hr_admin":
            pass
        elif actor.role == "dept_hr":
            stmt = stmt.where(Department.hr_user_id == actor.id, Department.is_active.is_(True))
        elif actor.department_id:
            stmt = stmt.where(Department.id == actor.department_id, Department.is_active.is_(True))
        else:
            return []

        depts = list((await session.execute(stmt)).scalars().all())
        if not depts:
            return []

        hr_ids = {d.hr_user_id for d in depts if d.hr_user_id}
        hr_map: Dict[str, User] = {}
        if hr_ids:
            hrs = (await session.execute(select(User).where(User.id.in_(hr_ids)))).scalars().all()
            hr_map = {h.id: h for h in hrs}

        dept_ids = [d.id for d in depts]
        cnt_rows = (
            await session.execute(
                select(User.department_id, User.role, func.count(User.id))
                .where(User.department_id.in_(dept_ids), User.is_active.is_(True))
                .group_by(User.department_id, User.role)
            )
        ).all()
        counts: Dict[str, Dict[str, int]] = {}
        for did, r, cnt in cnt_rows:
            if did:
                counts.setdefault(did, {})[r] = int(cnt)

        return [
            _serialize_department(
                d,
                hr_user=hr_map.get(d.hr_user_id) if d.hr_user_id else None,
                manager_count=counts.get(d.id, {}).get("manager", 0),
                employee_count=counts.get(d.id, {}).get("employee", 0),
            )
            for d in depts
        ]


async def _load_authorized_department(
    session: AsyncSession, actor: User, department_id: str
) -> Department:
    dept = await session.get(Department, department_id)
    if not dept:
        raise OrgError("Department not found.", status_code=404)
    if actor.role == "hr_admin":
        return dept
    if actor.role == "dept_hr" and dept.hr_user_id == actor.id and dept.is_active:
        return dept
    raise OrgError(
        "Unauthorized: you do not have access to this department.",
        status_code=403,
    )


async def get_department_stats_scoped(actor: User, department_id: str) -> Dict[str, Any]:
    if actor.role not in ("hr_admin", "dept_hr"):
        raise OrgError("Unauthorized.", status_code=403)
    async with get_session() as session:
        dept = await _load_authorized_department(session, actor, department_id)
        hr_row = await session.get(User, dept.hr_user_id) if dept.hr_user_id else None
        mgr_cnt = (
            await session.execute(
                select(func.count(User.id)).where(
                    User.department_id == dept.id, User.role == "manager", User.is_active.is_(True)
                )
            )
        ).scalar_one()
        emp_cnt = (
            await session.execute(
                select(func.count(User.id)).where(
                    User.department_id == dept.id, User.role == "employee", User.is_active.is_(True)
                )
            )
        ).scalar_one()
        pending_reqs = (
            await session.execute(
                select(func.count(LeaveRequest.id)).where(
                    LeaveRequest.department_id == dept.id, LeaveRequest.status == "pending"
                )
            )
        ).scalar_one()
        info = _serialize_department(dept, hr_user=hr_row, manager_count=mgr_cnt, employee_count=emp_cnt)
        info["pending_leave_requests"] = int(pending_reqs)
        return info


async def list_department_users_scoped(
    actor: User,
    department_id: str,
    *,
    role_filter: Optional[str] = None,
    include_inactive: bool = False,
) -> List[User]:
    if actor.role not in ("hr_admin", "dept_hr"):
        raise OrgError("Unauthorized.", status_code=403)
    async with get_session() as session:
        dept = await _load_authorized_department(session, actor, department_id)
        stmt = select(User).where(User.department_id == dept.id)
        if role_filter:
            stmt = stmt.where(User.role == role_filter)
        if not include_inactive:
            stmt = stmt.where(User.is_active.is_(True))
        return list((await session.execute(stmt.order_by(User.employee_id))).scalars().all())


async def create_organization_account(
    actor: User,
    *,
    name: str,
    employee_id: str,
    email: str,
    role: str,
    joining_date: date,
    temp_password: str,
    password_hash: str,
    department_id: Optional[str] = None,
    department_ids: Optional[List[str]] = None,
    manager_id: Optional[str] = None,
    job_title: str = "",
    office: str = "",
    employment_type: str = "permanent",
    employment_status: str = "probation",
    probation_status: Optional[str] = None,
    remote_compatible: bool = True,
    leave_year: Optional[int] = None,
    custom_balances: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
) -> Dict[str, Any]:
    """Create Dept HR, Manager, or Employee atomically with fixed org links, temp password, and leave balances."""
    if actor.role not in ("hr_admin", "dept_hr"):
        raise OrgError("Unauthorized: only HR Admin or Department HR can create accounts.", status_code=403)
    if role == "hr_admin":
        raise OrgError("Additional HR Admin accounts cannot be created.", status_code=403)
    if role not in ("dept_hr", "manager", "employee"):
        raise OrgError("Role must be one of: dept_hr, manager, employee.")
    if actor.role == "dept_hr" and role == "dept_hr":
        raise OrgError("Unauthorized: only HR Admin can create Department HR accounts.", status_code=403)

    if employment_type not in EMPLOYMENT_TYPES:
        raise OrgError(f"employment_type must be one of {EMPLOYMENT_TYPES}")
    if employment_status not in EMPLOYMENT_STATUSES or employment_status in ("pending_onboarding", "inactive"):
        raise OrgError("employment_status must be one of: probation, confirmed, not_applicable.")
    resolved_prob = probation_status or derive_probation_status(employment_type, employment_status)

    clean_eid = (employee_id or "").strip().upper()
    clean_email = (email or "").strip().lower()
    clean_name = (name or "").strip()
    if not clean_eid:
        raise OrgError("Employee ID is required.")
    if not clean_name or len(clean_name) < 2:
        raise OrgError("Full name must be at least 2 characters.")
    if "@" not in clean_email:
        raise OrgError("A valid email address is required.")

    async with get_session() as session:
        if (await session.execute(select(User.id).where(func.lower(User.email) == clean_email))).scalar_one_or_none():
            raise OrgError("A user with this email already exists.")
        if (await session.execute(select(User.id).where(func.upper(User.employee_id) == clean_eid))).scalar_one_or_none():
            raise OrgError(f"A user with employee_id '{clean_eid}' already exists.")

        dept_row: Optional[Department] = None
        dept_name = "Human Resources"
        mgr_eid: Optional[str] = None

        if role in ("manager", "employee"):
            if not department_id or not department_id.strip():
                raise OrgError(f"department_id is required when creating a {role}.")
            dept_row = await session.get(Department, department_id.strip())
            if not dept_row or not dept_row.is_active:
                raise OrgError("Department not found or inactive.", status_code=404)

            if actor.role == "dept_hr" and dept_row.hr_user_id != actor.id:
                raise OrgError(
                    "Unauthorized: Department HR can only create accounts within assigned departments.",
                    status_code=403,
                )

            # Operational check: department must have an active assigned Department HR
            if not dept_row.hr_user_id:
                raise OrgError(
                    f"Department '{dept_row.name}' is not operational yet because no Department HR is assigned."
                )
            dept_hr_user = await session.get(User, dept_row.hr_user_id)
            if not dept_hr_user or not dept_hr_user.is_active:
                raise OrgError(
                    f"Department '{dept_row.name}' does not have an active Department HR assigned."
                )
            dept_name = dept_row.name

            if role == "manager" and manager_id and manager_id.strip():
                raise OrgError("Managers do not require an operational reporting manager; leave manager_id blank.")

            if role == "employee":
                if not manager_id or not manager_id.strip():
                    raise OrgError("An eligible same-department reporting manager is required for employee onboarding.")
                cand_mgr = (
                    await session.execute(
                        select(User).where(func.upper(User.employee_id) == manager_id.strip().upper())
                    )
                ).scalar_one_or_none()
                if not cand_mgr or not cand_mgr.is_active:
                    raise OrgError(f"Reporting manager '{manager_id}' was not found or is inactive.")
                if cand_mgr.role != "manager":
                    raise OrgError(
                        "HR Admin and Department HR cannot be assigned as an employee's reporting manager."
                    )
                if cand_mgr.department_id != dept_row.id:
                    raise OrgError(
                        "Cross-department manager assignment is not allowed; the reporting manager must belong to the same department."
                    )
                mgr_eid = cand_mgr.employee_id
        else:
            # role == "dept_hr"
            if manager_id and manager_id.strip():
                raise OrgError("Department HR users cannot be assigned a reporting manager.")

        user = User(
            employee_id=clean_eid,
            name=clean_name,
            email=clean_email,
            password_hash=password_hash,
            role=role,
            department_id=dept_row.id if dept_row else None,
            department=dept_name,
            job_title=(job_title or "").strip(),
            manager_id=mgr_eid,
            office=(office or "").strip(),
            employment_type=employment_type,
            employment_status=employment_status,
            probation_status=resolved_prob,
            joining_date=joining_date,
            remote_compatible=bool(remote_compatible),
            is_active=True,
            must_change_password=True,
            token_version=1,
        )
        session.add(user)
        await session.flush()

        assigned_depts: List[Dict[str, Any]] = []
        if role == "dept_hr" and department_ids:
            for did in department_ids:
                d_row = (
                    await session.execute(
                        select(Department).where(Department.id == did.strip()).with_for_update()
                    )
                ).scalar_one_or_none()
                if not d_row or not d_row.is_active:
                    raise OrgError(f"Department '{did}' not found or inactive.")
                if d_row.hr_user_id is not None:
                    raise OrgError(f"Department '{d_row.name}' already has an assigned Department HR.")
                d_row.hr_user_id = user.id
                assigned_depts.append({"id": d_row.id, "code": d_row.code, "name": d_row.name, "is_active": d_row.is_active})
                session.add(
                    AuditLog(
                        actor_user_id=actor.id,
                        target_user_id=user.id,
                        target_department_id=d_row.id,
                        entity_type="department",
                        entity_id=d_row.id,
                        action="department_hr_assigned",
                        changes={"hr_user_id": {"before": None, "after": user.id}},
                    )
                )

        balances = await initialize_leave_balances_in_session(
            session,
            user,
            leave_year=leave_year,
            custom_balances=custom_balances,
        )

        session.add(
            AuditLog(
                actor_user_id=actor.id,
                target_user_id=user.id,
                target_department_id=user.department_id,
                entity_type="user",
                entity_id=user.id,
                action="user_created",
                changes={
                    "employee_id": {"before": None, "after": user.employee_id},
                    "role": {"before": None, "after": user.role},
                    "department_id": {"before": None, "after": user.department_id},
                    "department": {"before": None, "after": user.department},
                    "manager_id": {"before": None, "after": user.manager_id},
                    "joining_date": {"before": None, "after": _audit_val(user.joining_date)},
                    "must_change_password": {"before": None, "after": True},
                    "initialized_leave_types": {"before": None, "after": [b.leave_type for b in balances]},
                },
            )
        )
        await session.flush()
        return {
            "user": user,
            "temporary_password": temp_password,
            "balances": [serialize_balance(b) for b in balances],
            "assigned_departments": assigned_depts if role == "dept_hr" else None,
        }


async def _collect_dependencies(session: AsyncSession, target: User) -> Dict[str, Any]:
    direct_reports: List[Dict[str, str]] = []
    assigned_depts: List[Dict[str, str]] = []
    pending_approvals: List[Dict[str, str]] = []

    if target.role == "manager":
        reps = (
            await session.execute(
                select(User.employee_id, User.name).where(
                    User.manager_id == target.employee_id, User.is_active.is_(True)
                )
            )
        ).all()
        direct_reports = [{"employee_id": r[0], "name": r[1]} for r in reps]

        p_reqs = (
            await session.execute(
                select(LeaveRequest.request_id, LeaveRequest.employee_id, LeaveRequest.approval_stage).where(
                    LeaveRequest.manager_id == target.employee_id,
                    or_(
                        LeaveRequest.status == "pending",
                        LeaveRequest.approval_stage == "cancellation_pending_manager",
                    ),
                    LeaveRequest.approval_stage.in_(("pending_manager", "cancellation_pending_manager")),
                )
            )
        ).all()
        pending_approvals = [
            {"request_id": r[0], "employee_id": r[1], "approval_stage": r[2]} for r in p_reqs
        ]

    elif target.role == "dept_hr":
        depts = (
            await session.execute(
                select(Department).where(Department.hr_user_id == target.id, Department.is_active.is_(True))
            )
        ).scalars().all()
        assigned_depts = [{"id": d.id, "code": d.code, "name": d.name} for d in depts]
        dept_ids = [d.id for d in depts]
        conds = [LeaveRequest.hr_approver_id == target.employee_id]
        if dept_ids:
            conds.append(LeaveRequest.department_id.in_(dept_ids))
        p_reqs = (
            await session.execute(
                select(LeaveRequest.request_id, LeaveRequest.employee_id, LeaveRequest.approval_stage).where(
                    or_(*conds),
                    LeaveRequest.approval_stage.in_(
                        ("pending_hr", "pending_dept_hr", "cancellation_pending_dept_hr")
                    ),
                )
            )
        ).all()
        pending_approvals = [
            {"request_id": r[0], "employee_id": r[1], "approval_stage": r[2]} for r in p_reqs
        ]

    elif target.role == "employee":
        p_reqs = (
            await session.execute(
                select(LeaveRequest.request_id, LeaveRequest.employee_id, LeaveRequest.approval_stage).where(
                    LeaveRequest.employee_id == target.employee_id,
                    LeaveRequest.status == "pending",
                )
            )
        ).all()
        pending_approvals = [
            {"request_id": r[0], "employee_id": r[1], "approval_stage": r[2]} for r in p_reqs
        ]

    has_blocking = bool(direct_reports or assigned_depts or pending_approvals)
    return {
        "has_dependencies": has_blocking,
        "active_direct_reports": direct_reports,
        "assigned_departments": assigned_depts,
        "pending_approvals": pending_approvals,
    }


async def deactivate_account(
    actor: User,
    target_user_id: str,
    *,
    emergency_suspend: bool = False,
    reason: str = "",
) -> Dict[str, Any]:
    if actor.role != "hr_admin":
        raise OrgError("Unauthorized: only HR Admin can deactivate or suspend accounts.", status_code=403)

    async with get_session() as session:
        target = (
            await session.execute(select(User).where(User.id == target_user_id).with_for_update())
        ).scalar_one_or_none()
        if not target:
            raise OrgError("User not found.", status_code=404)
        if target.id == actor.id:
            raise OrgError("You cannot deactivate your own HR Admin account.")
        if target.role == "hr_admin" or _is_initial_admin_email(target.email):
            raise OrgError("The HR Admin account cannot be deactivated.", status_code=403)
        if not target.is_active and target.employment_status == "inactive":
            raise OrgError("Account is already deactivated.")

        deps = await _collect_dependencies(session, target)
        clean_reason = (reason or "").strip()

        if deps["has_dependencies"] and not emergency_suspend:
            parts = []
            if deps["active_direct_reports"]:
                parts.append(f"{len(deps['active_direct_reports'])} active direct report(s)")
            if deps["assigned_departments"]:
                parts.append(f"{len(deps['assigned_departments'])} assigned operational department(s)")
            if deps["pending_approvals"]:
                parts.append(f"{len(deps['pending_approvals'])} pending leave approval(s)")
            raise OrgError(
                "Ordinary deactivation blocked due to active dependencies: "
                + ", ".join(parts)
                + ". Resolve dependencies or use emergency security suspension if immediate access revocation is required.",
                status_code=409,
                details=deps,
            )

        if emergency_suspend and not clean_reason:
            raise OrgError("A security suspension reason is required for emergency_suspend.")

        prev_status = target.employment_status
        prev_active = target.is_active
        target.is_active = False
        target.employment_status = "inactive"
        target.token_version = int(target.token_version or 1) + 1

        action = "account_emergency_suspended" if emergency_suspend else "account_deactivated"
        session.add(
            AuditLog(
                actor_user_id=actor.id,
                target_user_id=target.id,
                target_department_id=target.department_id,
                entity_type="user",
                entity_id=target.id,
                action=action,
                changes={
                    "is_active": {"before": prev_active, "after": False},
                    "employment_status": {"before": prev_status, "after": "inactive"},
                    "reason": {"before": None, "after": clean_reason or "Administrative deactivation"},
                    "blocked_dependencies": {"before": None, "after": deps if deps["has_dependencies"] else None},
                },
            )
        )
        await session.flush()
        return {
            "user": target,
            "emergency_suspended": emergency_suspend,
            "blocked_workflows": deps if deps["has_dependencies"] else None,
        }


async def reactivate_account(
    actor: User,
    target_user_id: str,
    *,
    employment_status: Optional[str] = None,
) -> User:
    if actor.role != "hr_admin":
        raise OrgError("Unauthorized: only HR Admin can reactivate accounts.", status_code=403)
    async with get_session() as session:
        target = (
            await session.execute(select(User).where(User.id == target_user_id).with_for_update())
        ).scalar_one_or_none()
        if not target:
            raise OrgError("User not found.", status_code=404)
        if target.is_active and target.employment_status != "inactive":
            raise OrgError("Account is already active.")

        new_status = employment_status or ("confirmed" if target.probation_status == "completed" else "probation")
        if new_status not in ("confirmed", "probation", "not_applicable"):
            raise OrgError("employment_status must be confirmed, probation, or not_applicable when reactivating.")

        prev_status = target.employment_status
        prev_active = target.is_active
        target.is_active = True
        target.employment_status = new_status

        session.add(
            AuditLog(
                actor_user_id=actor.id,
                target_user_id=target.id,
                target_department_id=target.department_id,
                entity_type="user",
                entity_id=target.id,
                action="account_reactivated",
                changes={
                    "is_active": {"before": prev_active, "after": True},
                    "employment_status": {"before": prev_status, "after": new_status},
                },
            )
        )
        await session.flush()
        return target


async def list_audit_logs_scoped(actor: User, *, limit: int = 100) -> List[Dict[str, Any]]:
    if actor.role != "hr_admin":
        raise OrgError("Unauthorized: only HR Admin can view audit history.", status_code=403)
    async with get_session() as session:
        rows = (
            await session.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(min(limit, 500)))
        ).scalars().all()
        user_ids = {
            uid
            for r in rows
            for uid in (r.actor_user_id, r.target_user_id)
            if uid
        }
        dept_ids = {r.target_department_id for r in rows if r.target_department_id}
        umap: Dict[str, User] = {}
        if user_ids:
            urows = (await session.execute(select(User).where(User.id.in_(user_ids)))).scalars().all()
            umap = {u.id: u for u in urows}
        dmap: Dict[str, Department] = {}
        if dept_ids:
            drows = (await session.execute(select(Department).where(Department.id.in_(dept_ids)))).scalars().all()
            dmap = {d.id: d for d in drows}

        out = []
        for r in rows:
            act = umap.get(r.actor_user_id) if r.actor_user_id else None
            tgt = umap.get(r.target_user_id) if r.target_user_id else None
            dep = dmap.get(r.target_department_id) if r.target_department_id else None
            out.append(
                {
                    "id": r.id,
                    "action": r.action,
                    "entity_type": r.entity_type,
                    "entity_id": r.entity_id,
                    "actor": (
                        {"id": act.id, "employee_id": act.employee_id, "name": act.name, "role": act.role}
                        if act
                        else None
                    ),
                    "target_user": (
                        {"id": tgt.id, "employee_id": tgt.employee_id, "name": tgt.name, "role": tgt.role}
                        if tgt
                        else None
                    ),
                    "target_department": (
                        {"id": dep.id, "code": dep.code, "name": dep.name} if dep else None
                    ),
                    "changes": r.changes,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
            )
        return out
