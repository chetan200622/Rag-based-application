"""
Leave balance and leave request repository + HR onboarding & RBAC read services.

Phase 3:
  - Leave balance storage & deterministic initial allocation on HR onboarding.
  - Idempotent seeding/querying of leave balances and leave requests.
Phase 4:
  - Authorized, read-only HR & leave query services shared by FastMCP tools.
  - Approval, rejection, cancellation, and leave submission remain deferred to Phases 5-6.
"""
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.leave_policy import compute_initial_leave_entitlements
from core.timeutil import reference_today
from db.models import (
    AuditLog,
    EMPLOYMENT_STATUSES,
    EMPLOYMENT_TYPES,
    LEAVE_REQUEST_STATUSES,
    PROBATION_STATUSES,
    LeaveBalance,
    LeaveRequest,
    User,
)
from db.session import get_session
from db.user_repository import (
    _audit_val,
    derive_probation_status,
    is_initial_hr_admin,
    resolve_user,
    user_brief,
)

_LEAVE_TYPE_ALIASES = {
    "el": "EL",
    "earned": "EL",
    "earned leave": "EL",
    "earned_leave": "EL",
    "annual": "EL",
    "annual leave": "EL",
    "sl": "SL",
    "sick": "SL",
    "sick leave": "SL",
    "sick_leave": "SL",
    "medical": "SL",
    "cl": "CL",
    "casual": "CL",
    "casual leave": "CL",
    "casual_leave": "CL",
    "lwp": "LWP",
    "unpaid": "LWP",
    "leave without pay": "LWP",
    "leave_without_pay": "LWP",
}


class LeaveError(Exception):
    """Domain validation or authorization error for leave/onboarding operations."""


def normalize_leave_type(value: Optional[str], *, allow_lwp: bool = True) -> Optional[str]:
    if value is None or not str(value).strip():
        return None
    key = str(value).strip().lower().replace("-", " ")
    mapped = _LEAVE_TYPE_ALIASES.get(key)
    if not mapped or (not allow_lwp and mapped == "LWP"):
        allowed = "EL, SL, CL, LWP" if allow_lwp else "EL, SL, CL"
        raise LeaveError(f"Unknown leave type '{value}'. Use one of: {allowed}.")
    return mapped


def normalize_request_status(value: Optional[str]) -> Optional[str]:
    if value is None or not str(value).strip():
        return None
    key = str(value).strip().lower()
    if key == "withdrawn":
        key = "cancelled"
    if key not in LEAVE_REQUEST_STATUSES:
        raise LeaveError(
            f"Unknown request status '{value}'. Use one of: {', '.join(LEAVE_REQUEST_STATUSES)}."
        )
    return key


def serialize_balance(b: LeaveBalance) -> Dict[str, Any]:
    return {
        "id": b.id,
        "employee_id": b.employee_id,
        "leave_type": b.leave_type,
        "leave_year": b.leave_year,
        "allocated_days": float(b.allocated_days) if b.allocated_days is not None else None,
        "used_days": float(b.used_days) if b.used_days is not None else None,
        "remaining_days": float(b.remaining_days),
        "reserved_days": float(b.reserved_days),
        "available_days": b.available_days,
        "created_at": b.created_at.isoformat() if b.created_at else None,
        "updated_at": b.updated_at.isoformat() if b.updated_at else None,
    }


def serialize_leave_request(
    r: LeaveRequest,
    *,
    employee_name: Optional[str] = None,
    manager_name: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "id": r.id,
        "request_id": r.request_id,
        "employee_id": r.employee_id,
        "employee_name": employee_name,
        "manager_id": r.manager_id,
        "manager_name": manager_name,
        "leave_type": r.leave_type,
        "start_date": r.start_date.isoformat() if r.start_date else None,
        "end_date": r.end_date.isoformat() if r.end_date else None,
        "working_days": float(r.working_days),
        "reason": r.reason or "",
        "status": r.status,
        "requires_hr_approval": bool(getattr(r, "requires_hr_approval", False)),
        "approval_stage": getattr(r, "approval_stage", "pending_manager"),
        "manager_decision": getattr(r, "manager_decision", None),
        "manager_decided_by": getattr(r, "manager_decided_by", None),
        "manager_remarks": r.manager_remarks,
        "hr_decision": getattr(r, "hr_decision", None),
        "hr_decided_by": getattr(r, "hr_decided_by", None),
        "hr_remarks": getattr(r, "hr_remarks", None),
        "submitted_date": r.submitted_date.isoformat() if r.submitted_date else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


def _full_hr_profile(u: User, manager: Optional[User] = None) -> Dict[str, Any]:
    return {
        "employee_id": u.employee_id,
        "name": u.name,
        "email": u.email,
        "role": u.role,
        "department": u.department,
        "designation": u.job_title,
        "office": u.office or None,
        "joining_date": u.joining_date.isoformat() if u.joining_date else None,
        "employment_type": u.employment_type,
        "employment_status": u.employment_status,
        "probation_status": u.probation_status,
        "remote_compatible": bool(u.remote_compatible),
        "manager_id": u.manager_id,
        "manager_name": manager.name if manager else None,
        "pending_onboarding": u.employment_status == "pending_onboarding",
    }


def _directory_profile(u: User, *, include_email: bool = False) -> Dict[str, Any]:
    out = {
        **user_brief(u),
        "designation": u.job_title,
        "office": u.office or None,
    }
    if include_email:
        out["email"] = u.email
    return out


async def _resolve_authorized_target(
    session: AsyncSession,
    actor_row: User,
    employee_ref: Optional[str],
    *,
    purpose: str = "records",
) -> Tuple[Optional[User], Optional[Dict[str, Any]]]:
    """Resolve `employee_ref` strictly within the caller's RBAC scope.

    Returns (target_user, error_payload). Never trusts LLM-supplied IDs as proof
    of authorization.
    """
    ref = (employee_ref or "").strip()
    if not ref or ref.lower() in ("me", "myself", "self", "i", "my"):
        return actor_row, None

    low = ref.lower().lstrip("@")
    if low in (actor_row.employee_id.lower(), actor_row.email.lower(), actor_row.name.lower()):
        return actor_row, None

    if actor_row.role == "employee":
        return None, {
            "error": f"Unauthorized: employees can only access their own {purpose}.",
            "unauthorized": True,
        }

    match, candidates = await resolve_user(session, ref, actor_row)
    if actor_row.role == "manager":
        if match:
            if match.id != actor_row.id and match.manager_id != actor_row.employee_id:
                return None, {
                    "error": f"Unauthorized: managers can only access {purpose} for their direct reports.",
                    "unauthorized": True,
                }
            return match, None
        if candidates:
            authorized_cands = [
                c for c in candidates if c.id == actor_row.id or c.manager_id == actor_row.employee_id
            ]
            if len(authorized_cands) == 1:
                return authorized_cands[0], None
            if authorized_cands:
                return None, {
                    "error": "Multiple direct reports match. Please specify which employee you meant.",
                    "candidates": [user_brief(c) for c in authorized_cands],
                }
            return None, {
                "error": f"Unauthorized: managers can only access {purpose} for their direct reports.",
                "unauthorized": True,
            }
        return None, {"error": f"No direct report matching '{employee_ref}' was found."}

    # HR scope
    if match:
        return match, None
    if candidates:
        return None, {
            "error": "Multiple employees match. Please specify which employee you meant.",
            "candidates": [user_brief(c) for c in candidates],
        }
    return None, {"error": f"Employee '{employee_ref}' not found."}


async def get_leave_balances(employee_id: str, leave_year: Optional[int] = None) -> List[Dict[str, Any]]:
    async with get_session() as session:
        q = select(LeaveBalance).where(LeaveBalance.employee_id == employee_id)
        if leave_year is not None:
            q = q.where(LeaveBalance.leave_year == leave_year)
        rows = (
            await session.execute(q.order_by(LeaveBalance.leave_year.desc(), LeaveBalance.leave_type))
        ).scalars().all()
        return [serialize_balance(b) for b in rows]


async def get_leave_requests(employee_id: str) -> List[Dict[str, Any]]:
    async with get_session() as session:
        q = (
            select(LeaveRequest)
            .where(LeaveRequest.employee_id == employee_id)
            .order_by(LeaveRequest.submitted_date.desc(), LeaveRequest.id.desc())
        )
        rows = (await session.execute(q)).scalars().all()
        return [serialize_leave_request(r) for r in rows]


# --------------------------------------------------------------------------
# Phase 4 Read-Only RBAC Services (called by FastMCP tools)
# --------------------------------------------------------------------------


async def read_employee_profile(actor: User, employee: Optional[str] = None) -> Dict[str, Any]:
    """Read an employee's HR profile (own/direct-report/HR) or safe directory subset."""
    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        if not actor_row or not actor_row.is_active:
            return {"error": "Authenticated user not found or inactive."}

        ref = (employee or "").strip()
        is_self = not ref or ref.lower() in ("me", "myself", "self", "i", "my")
        if is_self:
            target = actor_row
        else:
            match, candidates = await resolve_user(session, ref, actor_row)
            if candidates:
                return {
                    "error": "Multiple employees match. Please clarify which employee you meant.",
                    "candidates": [user_brief(c) for c in candidates],
                }
            if not match:
                return {"error": f"Employee '{employee}' not found."}
            target = match

        is_authorized_full = (
            target.id == actor_row.id
            or actor_row.role == "hr"
            or (actor_row.role == "manager" and target.manager_id == actor_row.employee_id)
        )
        if not is_authorized_full:
            return {
                "scope": "public_directory_only",
                "employee": _directory_profile(target, include_email=(actor_row.role == "manager")),
                "notice": (
                    "Only basic directory information is shown. Private HR details "
                    "(joining date, probation status, employment status, manager) are restricted."
                ),
            }

        mgr = None
        if target.manager_id:
            mgr = (
                await session.execute(select(User).where(User.employee_id == target.manager_id))
            ).scalar_one_or_none()
        profile = _full_hr_profile(target, mgr)
        out: Dict[str, Any] = {"scope": "hr_profile", "employee": profile}
        if profile["pending_onboarding"]:
            out["notice"] = (
                "This account is currently pending HR onboarding; employment details and "
                "leave balances have not been configured yet."
            )
        return out


async def read_leave_balances(
    actor: User,
    *,
    employee: Optional[str] = None,
    leave_type: Optional[str] = None,
    leave_year: Optional[int] = None,
) -> Dict[str, Any]:
    """Read authorized leave balances preserving NULL usage and half-day precision."""
    ltype = normalize_leave_type(leave_type, allow_lwp=False)
    if leave_year is not None and not (2000 <= int(leave_year) <= 2100):
        raise LeaveError(f"Invalid leave_year '{leave_year}'.")

    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        target, err = await _resolve_authorized_target(
            session, actor_row, employee, purpose="leave balances"
        )
        if err:
            return err

        if target.employment_status == "pending_onboarding":
            return {
                "employee_id": target.employee_id,
                "employee_name": target.name,
                "pending_onboarding": True,
                "balances": [],
                "message": "Leave balances are not available because HR onboarding is still pending.",
            }

        requested_year = int(leave_year) if leave_year is not None else None
        effective_year = requested_year if requested_year is not None else reference_today().year

        def _query(yr: int):
            stmt = select(LeaveBalance).where(
                LeaveBalance.employee_id == target.employee_id,
                LeaveBalance.leave_year == yr,
            )
            if ltype:
                stmt = stmt.where(LeaveBalance.leave_type == ltype)
            return stmt.order_by(LeaveBalance.leave_type)

        rows = (await session.execute(_query(effective_year))).scalars().all()

        # When year was not explicitly specified and the host year has no rows,
        # fall back to the latest leave year recorded in PostgreSQL for this employee.
        if not rows and requested_year is None:
            latest_yr = (
                await session.execute(
                    select(func.max(LeaveBalance.leave_year)).where(
                        LeaveBalance.employee_id == target.employee_id
                    )
                )
            ).scalar_one_or_none()
            if latest_yr is not None:
                effective_year = int(latest_yr)
                rows = (await session.execute(_query(effective_year))).scalars().all()

        if not rows:
            return {
                "employee_id": target.employee_id,
                "employee_name": target.name,
                "leave_year": effective_year,
                "missing_record": True,
                "balances": [],
                "message": (
                    f"No leave balance record found for {target.employee_id} in {effective_year}"
                    + (f" for leave type {ltype}." if ltype else ".")
                ),
            }

        return {
            "employee_id": target.employee_id,
            "employee_name": target.name,
            "leave_year": effective_year,
            "snapshot_date": reference_today().isoformat(),
            "balances": [serialize_balance(b) for b in rows],
        }


async def read_leave_requests(
    actor: User,
    *,
    employee: Optional[str] = None,
    status: Optional[str] = None,
    leave_type: Optional[str] = None,
    start_from: Optional[date] = None,
    end_to: Optional[date] = None,
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read authorized leave requests with optional filters."""
    st = normalize_request_status(status)
    ltype = normalize_leave_type(leave_type, allow_lwp=True)
    if start_from and end_to and start_from > end_to:
        raise LeaveError("start_from cannot be after end_to.")

    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        target, err = await _resolve_authorized_target(
            session, actor_row, employee, purpose="leave requests"
        )
        if err:
            return err

        if request_id and request_id.strip():
            rid = request_id.strip().upper()
            req = (
                await session.execute(
                    select(LeaveRequest).where(func.upper(LeaveRequest.request_id) == rid)
                )
            ).scalar_one_or_none()
            if not req:
                return {"count": 0, "requests": [], "message": f"Leave request '{rid}' not found."}
            allowed = (
                req.employee_id == actor_row.employee_id
                or actor_row.role == "hr"
                or (
                    actor_row.role == "manager"
                    and (
                        req.manager_id == actor_row.employee_id
                        or (
                            await session.execute(
                                select(User.id).where(
                                    User.employee_id == req.employee_id,
                                    User.manager_id == actor_row.employee_id,
                                )
                            )
                        ).scalar_one_or_none()
                        is not None
                    )
                )
            )
            if not allowed:
                return {
                    "error": "Unauthorized: you cannot access another employee's leave request.",
                    "unauthorized": True,
                }
            if target.employee_id != actor_row.employee_id and req.employee_id != target.employee_id:
                return {"count": 0, "requests": []}
            rows = [req]
        else:
            stmt = select(LeaveRequest).where(LeaveRequest.employee_id == target.employee_id)
            if st:
                stmt = stmt.where(LeaveRequest.status == st)
            if ltype:
                stmt = stmt.where(LeaveRequest.leave_type == ltype)
            if start_from:
                stmt = stmt.where(LeaveRequest.end_date >= start_from)
            if end_to:
                stmt = stmt.where(LeaveRequest.start_date <= end_to)
            rows = (
                await session.execute(
                    stmt.order_by(LeaveRequest.submitted_date.desc(), LeaveRequest.id.desc())
                )
            ).scalars().all()

        eids = {r.employee_id for r in rows} | {r.manager_id for r in rows if r.manager_id}
        names: Dict[str, str] = {}
        if eids:
            urows = (await session.execute(select(User).where(User.employee_id.in_(eids)))).scalars().all()
            names = {u.employee_id: u.name for u in urows}

        return {
            "employee_id": target.employee_id,
            "count": len(rows),
            "requests": [
                serialize_leave_request(
                    r,
                    employee_name=names.get(r.employee_id),
                    manager_name=names.get(r.manager_id) if r.manager_id else None,
                )
                for r in rows
            ],
            "approval_policy_note": (
                "Routine EL, SL, and CL requests are reviewed by the reporting manager; "
                "EL > 5 working days and LWP require both manager and HR approval per HR-01/HR-11."
            ),
        }


async def read_manager_details(actor: User) -> Dict[str, Any]:
    """Retrieve the authenticated employee's assigned reporting manager."""
    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        if not actor_row:
            return {"error": "Authenticated user not found."}
        if not actor_row.manager_id:
            return {
                "assigned": False,
                "employee_id": actor_row.employee_id,
                "manager": None,
                "message": "No reporting manager is currently assigned to your profile.",
            }
        mgr = (
            await session.execute(select(User).where(User.employee_id == actor_row.manager_id))
        ).scalar_one_or_none()
        if not mgr:
            return {
                "assigned": False,
                "employee_id": actor_row.employee_id,
                "manager": None,
                "message": "Assigned manager record was not found.",
            }
        return {
            "assigned": True,
            "employee_id": actor_row.employee_id,
            "manager": {
                "manager_id": mgr.employee_id,
                "name": mgr.name,
                "department": mgr.department,
                "designation": mgr.job_title,
                "office": mgr.office or None,
                "email": mgr.email,
            },
            "approval_note": (
                "Your reporting manager approves routine leave requests. Per HR-01/HR-11, "
                "EL longer than 5 working days and LWP require both manager and HR approval."
            ),
        }


async def read_team_members(
    actor: User,
    *,
    department: Optional[str] = None,
    employee: Optional[str] = None,
) -> Dict[str, Any]:
    """Retrieve direct reports (for managers) or filtered employees (for HR)."""
    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        if actor_row.role not in ("manager", "hr"):
            return {
                "error": "Unauthorized: only managers and HR can view team member reports.",
                "unauthorized": True,
            }

        stmt = select(User).where(User.is_active.is_(True))
        if actor_row.role == "manager":
            # Strictly use actual manager_id reporting links, never department matching.
            stmt = stmt.where(User.manager_id == actor_row.employee_id)
        if department:
            stmt = stmt.where(func.lower(User.department) == department.strip().lower())

        rows = list((await session.execute(stmt.order_by(User.employee_id))).scalars().all())

        if employee and employee.strip():
            low = employee.strip().lower()
            if low not in ("me", "myself", "self", "i", "my", actor_row.employee_id.lower(), actor_row.name.lower()):
                rows = [
                    u for u in rows
                    if low in u.employee_id.lower() or low in u.name.lower() or low in u.email.lower()
                ]

        mgr_ids = {u.manager_id for u in rows if u.manager_id}
        mgr_map: Dict[str, User] = {}
        if mgr_ids:
            mrows = (await session.execute(select(User).where(User.employee_id.in_(mgr_ids)))).scalars().all()
            mgr_map = {m.employee_id: m for m in mrows}

        return {
            "scope": "all_employees" if actor_row.role == "hr" else "direct_reports",
            "manager_id": actor_row.employee_id if actor_row.role == "manager" else None,
            "count": len(rows),
            "team_members": [_full_hr_profile(u, mgr_map.get(u.manager_id)) for u in rows],
        }


async def read_team_leave_requests(
    actor: User,
    *,
    employee: Optional[str] = None,
    status: Optional[str] = None,
    leave_type: Optional[str] = None,
    start_from: Optional[date] = None,
    end_to: Optional[date] = None,
) -> Dict[str, Any]:
    """Read leave requests for direct reports / assigned approver (manager) or all (HR)."""
    st = normalize_request_status(status)
    ltype = normalize_leave_type(leave_type, allow_lwp=True)
    if start_from and end_to and start_from > end_to:
        raise LeaveError("start_from cannot be after end_to.")

    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        if actor_row.role not in ("manager", "hr"):
            return {
                "error": "Unauthorized: only managers and HR can access team leave requests.",
                "unauthorized": True,
            }

        target_emp_id: Optional[str] = None
        if employee and employee.strip():
            target, err = await _resolve_authorized_target(
                session, actor_row, employee, purpose="team leave requests"
            )
            if err:
                return err
            target_emp_id = target.employee_id

        stmt = select(LeaveRequest)
        if actor_row.role == "manager":
            report_eids = list(
                (
                    await session.execute(
                        select(User.employee_id).where(User.manager_id == actor_row.employee_id)
                    )
                ).scalars().all()
            )
            if report_eids:
                stmt = stmt.where(
                    or_(
                        LeaveRequest.manager_id == actor_row.employee_id,
                        LeaveRequest.employee_id.in_(report_eids),
                    )
                )
            else:
                stmt = stmt.where(LeaveRequest.manager_id == actor_row.employee_id)

        if target_emp_id:
            stmt = stmt.where(LeaveRequest.employee_id == target_emp_id)
        if st:
            stmt = stmt.where(LeaveRequest.status == st)
        if ltype:
            stmt = stmt.where(LeaveRequest.leave_type == ltype)
        if start_from:
            stmt = stmt.where(LeaveRequest.end_date >= start_from)
        if end_to:
            stmt = stmt.where(LeaveRequest.start_date <= end_to)

        rows = (
            await session.execute(
                stmt.order_by(LeaveRequest.submitted_date.desc(), LeaveRequest.id.desc())
            )
        ).scalars().all()

        eids = {r.employee_id for r in rows} | {r.manager_id for r in rows if r.manager_id}
        names: Dict[str, str] = {}
        if eids:
            urows = (await session.execute(select(User).where(User.employee_id.in_(eids)))).scalars().all()
            names = {u.employee_id: u.name for u in urows}

        return {
            "scope": "all_requests" if actor_row.role == "hr" else "team_requests",
            "count": len(rows),
            "requests": [
                serialize_leave_request(
                    r,
                    employee_name=names.get(r.employee_id),
                    manager_name=names.get(r.manager_id) if r.manager_id else None,
                )
                for r in rows
            ],
        }


# --------------------------------------------------------------------------
# Seeding & Onboarding helpers (Phase 3)
# --------------------------------------------------------------------------


async def ensure_leave_balance(
    session: AsyncSession,
    *,
    employee_id: str,
    leave_type: str,
    leave_year: int,
    remaining_days: float,
    reserved_days: float = 0.0,
    allocated_days: Optional[float] = None,
    used_days: Optional[float] = None,
) -> LeaveBalance:
    """Insert a LeaveBalance row if missing; never overwrite or reset an existing row."""
    if leave_type not in ("EL", "SL", "CL"):
        raise LeaveError(f"Unsupported balance leave_type: {leave_type}")
    if remaining_days < 0 or reserved_days < 0:
        raise LeaveError("Leave balance days cannot be negative.")
    if reserved_days > remaining_days:
        raise LeaveError("Reserved days cannot exceed remaining days.")
    if allocated_days is not None and allocated_days < 0:
        raise LeaveError("Allocated days cannot be negative.")
    if used_days is not None and used_days < 0:
        raise LeaveError("Used days cannot be negative.")

    existing = (
        await session.execute(
            select(LeaveBalance).where(
                LeaveBalance.employee_id == employee_id,
                LeaveBalance.leave_year == leave_year,
                LeaveBalance.leave_type == leave_type,
            )
        )
    ).scalar_one_or_none()
    if existing:
        return existing

    bal = LeaveBalance(
        employee_id=employee_id,
        leave_type=leave_type,
        leave_year=leave_year,
        allocated_days=allocated_days,
        used_days=used_days,
        remaining_days=float(remaining_days),
        reserved_days=float(reserved_days),
    )
    session.add(bal)
    await session.flush()
    return bal


async def initialize_leave_balances_in_session(
    session: AsyncSession,
    user: User,
    *,
    leave_year: Optional[int] = None,
    as_of: Optional[date] = None,
    custom_balances: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
) -> List[LeaveBalance]:
    """Initialize EL/SL/CL balances for a user without resetting existing rows."""
    ref_date = as_of or reference_today()
    year = leave_year or ref_date.year

    if custom_balances is not None:
        source_map = custom_balances
    else:
        if not user.joining_date:
            raise LeaveError("joining_date is required to compute policy-based leave allocations.")
        source_map = compute_initial_leave_entitlements(
            employment_type=user.employment_type,
            joining_date=user.joining_date,
            leave_year=year,
            as_of=ref_date,
        )

    out: List[LeaveBalance] = []
    for ltype in ("EL", "SL", "CL"):
        spec = source_map.get(ltype)
        if spec is None:
            continue
        bal = await ensure_leave_balance(
            session,
            employee_id=user.employee_id,
            leave_type=ltype,
            leave_year=year,
            remaining_days=float(spec.get("remaining_days", 0.0)),
            reserved_days=float(spec.get("reserved_days", 0.0)),
            allocated_days=spec.get("allocated_days"),
            used_days=spec.get("used_days"),
        )
        out.append(bal)
    return out


async def onboard_employee(
    actor: User,
    target_user_id: str,
    *,
    joining_date: date,
    employment_type: str = "permanent",
    employment_status: str = "probation",
    probation_status: Optional[str] = None,
    manager_id: Optional[str] = None,
    department: Optional[str] = None,
    job_title: Optional[str] = None,
    office: Optional[str] = None,
    remote_compatible: Optional[bool] = None,
    leave_year: Optional[int] = None,
    as_of: Optional[date] = None,
    custom_balances: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
) -> Dict[str, Any]:
    """HR-only onboarding workflow: sets employment details and initializes leave balances."""
    if actor.role != "hr":
        raise LeaveError("Only HR administrators can onboard employees.")
    if employment_type not in EMPLOYMENT_TYPES:
        raise LeaveError(f"employment_type must be one of {EMPLOYMENT_TYPES}")
    if employment_status not in EMPLOYMENT_STATUSES or employment_status == "pending_onboarding":
        raise LeaveError("employment_status must be one of: probation, confirmed, not_applicable, inactive")
    resolved_prob = probation_status or derive_probation_status(employment_type, employment_status)
    if resolved_prob not in PROBATION_STATUSES:
        raise LeaveError(f"probation_status must be one of {PROBATION_STATUSES}")

    async with get_session() as session:
        peek = (
            await session.execute(select(User.role).where(User.id == target_user_id))
        ).first()
        if not peek:
            raise LeaveError("Employee account not found.")
        if peek[0] == "hr" and employment_status == "inactive":
            await session.execute(
                select(User.id)
                .where(User.role == "hr", User.is_active.is_(True))
                .order_by(User.id)
                .with_for_update()
            )
        res = await session.execute(
            select(User).where(User.id == target_user_id).with_for_update()
        )
        user = res.scalar_one_or_none()
        if not user:
            raise LeaveError("Employee account not found.")

        if employment_status == "inactive":
            if user.id == actor.id:
                raise LeaveError("You can't deactivate your own account.")
            if is_initial_hr_admin(user):
                raise LeaveError("The initial HR Admin account cannot be deactivated.")
            if user.role == "hr":
                if not is_initial_hr_admin(actor):
                    raise LeaveError(
                        "Unauthorized: only the initial HR Admin can deactivate another HR account."
                    )
                hr_ids = (
                    await session.execute(
                        select(User.id)
                        .where(User.role == "hr", User.is_active.is_(True))
                        .order_by(User.id)
                        .with_for_update()
                    )
                ).scalars().all()
                if not [uid for uid in hr_ids if uid != user.id]:
                    raise LeaveError("Cannot deactivate the last active HR Admin.")

        tracked = (
            "joining_date",
            "employment_type",
            "employment_status",
            "probation_status",
            "manager_id",
            "department",
            "job_title",
            "office",
            "remote_compatible",
            "is_active",
        )
        before_vals = {f: getattr(user, f) for f in tracked}

        if manager_id is not None:
            mgr_eid = manager_id.strip() if manager_id else None
            if mgr_eid:
                if mgr_eid == user.employee_id:
                    raise LeaveError("An employee cannot be their own manager.")
                mgr = (await session.execute(select(User).where(User.employee_id == mgr_eid))).scalar_one_or_none()
                if not mgr or not mgr.is_active:
                    raise LeaveError(f"Assigned manager '{mgr_eid}' was not found or is inactive.")
                user.manager_id = mgr_eid
            else:
                user.manager_id = None

        user.joining_date = joining_date
        user.employment_type = employment_type
        user.employment_status = employment_status
        user.probation_status = resolved_prob
        if employment_status == "inactive":
            user.is_active = False
        if department is not None and department.strip():
            user.department = department.strip()
        if job_title is not None:
            user.job_title = job_title.strip()
        if office is not None:
            user.office = office.strip()
        if remote_compatible is not None:
            user.remote_compatible = bool(remote_compatible)

        await session.flush()
        balances = await initialize_leave_balances_in_session(
            session,
            user,
            leave_year=leave_year,
            as_of=as_of,
            custom_balances=custom_balances,
        )
        changes: Dict[str, Dict[str, Any]] = {}
        for f in tracked:
            old_v = before_vals[f]
            new_v = getattr(user, f)
            if old_v != new_v:
                changes[f] = {"before": _audit_val(old_v), "after": _audit_val(new_v)}
        changes["initialized_leave_types"] = {
            "before": None,
            "after": [b.leave_type for b in balances],
        }
        session.add(
            AuditLog(
                actor_user_id=actor.id,
                target_user_id=user.id,
                action="user_onboarded",
                changes=changes,
            )
        )
        await session.flush()
        return {
            "employee_id": user.employee_id,
            "user_id": user.id,
            "employment_type": user.employment_type,
            "employment_status": user.employment_status,
            "probation_status": user.probation_status,
            "manager_id": user.manager_id,
            "joining_date": user.joining_date.isoformat(),
            "office": user.office,
            "balances": [serialize_balance(b) for b in balances],
        }
