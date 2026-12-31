"""Work From Home (WFH) eligibility, weekly limit tracking, and 4-role workflow service.

All policy rules strictly follow Asterbridge Technologies HR-02 (Hybrid Work & Remote Work Policy),
HR-05 (Probation), HR-11 (Approval Workflow), and HR-12 (Office Holiday Calendar).

Key design points:
- Full-day WFH only (partial-day WFH is out of scope).
- WFH is working time, NOT leave: EL/SL/CL balances are never modified.
- Weekly capacity is computed live from `wfh_requests` rows per Monday-Sunday week.
- Row-level locking (`SELECT ... FROM users FOR UPDATE`) prevents concurrent overbooking.
- 4-role approval routing (adaptation of HR-02 + HR-11):
    Routine / Emergency:
      employee  -> assigned manager -> approved
      manager   -> assigned dept_hr -> approved
      dept_hr   -> hr_admin         -> approved
      hr_admin  -> direct validated & audited recording
    Extended (>2 days/week or explicit request_type='extended'):
      employee  -> manager -> dept_hr -> approved
      manager   -> dept_hr -> hr_admin -> approved
      dept_hr   -> hr_admin -> approved
      hr_admin  -> direct validated & audited recording
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, or_, select

from core.leave_policy import (
    LEAVE_POLICY_RULES,
    calculate_working_days,
    get_office_holidays_for_year,
    working_days_notice_between,
)
from core.timeutil import parse_date, reference_today
from db.leave_workflow_service import create_pending_confirmation
from db.mcp_admin_service import _consume_confirmation, _finalize_confirmation
from db.models import (
    AuditLog,
    Department,
    LeaveRequest,
    Notification,
    User,
    WfhRequest,
)
from db.session import get_session

WFH_WEEKLY_LIMIT = int(LEAVE_POLICY_RULES["wfh"]["max_routine_days_per_week"])  # 2


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def week_bounds(d: date) -> Tuple[date, date]:
    """Return (Monday, Sunday) for the week containing `d`."""
    mon = d - timedelta(days=d.weekday())
    sun = mon + timedelta(days=6)
    return mon, sun


def _iter_working_days(start_date: date, end_date: date, office: Optional[str]) -> List[date]:
    """Return scheduled working days in [start_date, end_date] excluding Sat/Sun & office holidays."""
    hols: Dict[int, Dict[date, str]] = {}
    for yr in range(start_date.year, end_date.year + 1):
        hmap, _ = get_office_holidays_for_year(yr, office)
        hols[yr] = hmap
    out: List[date] = []
    cur = start_date
    while cur <= end_date:
        if cur.weekday() < 5 and cur not in hols.get(cur.year, {}):
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _normalize_wfh_type(raw: Optional[str]) -> str:
    val = (raw or "routine").strip().lower()
    if val in ("regular", "normal", "standard", "routine", ""):
        return "routine"
    if val in ("emergency", "urgent", "same_day", "same-day"):
        return "emergency"
    if val in ("extended", "exception", "long_term", "long-term"):
        return "extended"
    raise ValueError(f"Unknown WFH category '{raw}'. Use routine, emergency, or extended.")


def _serialize_wfh(r: WfhRequest, users_by_eid: Dict[str, User]) -> Dict[str, Any]:
    emp = users_by_eid.get(r.employee_id)
    mgr = users_by_eid.get(r.manager_id) if r.manager_id else None
    hr = users_by_eid.get(r.hr_approver_id) if r.hr_approver_id else None
    adm = users_by_eid.get(r.admin_approver_id) if r.admin_approver_id else None
    return {
        "request_id": r.request_id,
        "employee_id": r.employee_id,
        "employee_name": emp.name if emp else r.employee_id,
        "applicant_role": r.applicant_role,
        "department": emp.department if emp else None,
        "department_id": r.department_id,
        "office": emp.office if emp else None,
        "start_date": r.start_date.isoformat(),
        "end_date": r.end_date.isoformat(),
        "working_days": float(r.working_days),
        "request_type": r.request_type,
        "reason": r.reason or "",
        "status": r.status,
        "approval_stage": r.approval_stage,
        "manager_id": r.manager_id,
        "manager_name": mgr.name if mgr else None,
        "manager_decision": r.manager_decision,
        "manager_remarks": r.manager_remarks,
        "hr_approver_id": r.hr_approver_id,
        "hr_approver_name": hr.name if hr else None,
        "hr_decision": r.hr_decision,
        "hr_remarks": r.hr_remarks,
        "admin_approver_id": r.admin_approver_id,
        "admin_approver_name": adm.name if adm else None,
        "admin_decision": r.admin_decision,
        "admin_remarks": r.admin_remarks,
        "cancellation_reason": r.cancellation_reason,
        "submitted_date": r.submitted_date.isoformat() if r.submitted_date else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


async def _users_by_eids(session, eids: set) -> Dict[str, User]:
    clean = {e for e in eids if e}
    if not clean:
        return {}
    rows = (await session.execute(select(User).where(User.employee_id.in_(clean)))).scalars().all()
    return {u.employee_id: u for u in rows}


async def _dept_hr_dept_ids(session, user: User) -> List[str]:
    rows = (
        await session.execute(
            select(Department.id).where(Department.hr_user_id == user.id, Department.is_active.is_(True))
        )
    ).scalars().all()
    return list(rows)


async def _find_dept_hr(session, dept_id: Optional[str]) -> Optional[User]:
    if not dept_id:
        return None
    dept = await session.get(Department, dept_id)
    if not dept or not dept.hr_user_id:
        return None
    hr = await session.get(User, dept.hr_user_id)
    return hr if (hr and hr.is_active) else None


async def _find_hr_admin(session) -> Optional[User]:
    rows = (
        await session.execute(
            select(User).where(User.role == "hr_admin", User.is_active.is_(True)).order_by(User.created_at.asc())
        )
    ).scalars().all()
    return rows[0] if rows else None


async def _next_wfh_id(session, year: int) -> str:
    prefix = f"WFH-{str(year)[-2:]}"
    rows = (
        await session.execute(
            select(WfhRequest.request_id).where(WfhRequest.request_id.like(f"{prefix}%"))
        )
    ).scalars().all()
    max_seq = 0
    for rid in rows:
        tail = rid[len(prefix):]
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1:03d}"


def _audit(
    session,
    *,
    actor_user_id: str,
    target_user_id: Optional[str],
    department_id: Optional[str],
    request_id: str,
    action: str,
    changes: Dict[str, Any],
) -> None:
    session.add(
        AuditLog(
            actor_user_id=actor_user_id,
            target_user_id=target_user_id,
            target_department_id=department_id,
            entity_type="wfh_request",
            entity_id=request_id,
            action=action,
            changes=changes,
        )
    )


def _notify_dedup(
    session,
    *,
    user_id: str,
    kind: str,
    title: str,
    body: str,
    reference_id: str,
    dedup_key: str,
) -> None:
    session.add(
        Notification(
            user_id=user_id,
            kind=kind,
            title=title,
            body=body,
            reference_id=reference_id,
            dedup_key=dedup_key,
        )
    )


async def _weekly_usage_for_range(
    session,
    emp: User,
    target_date: date,
    *,
    exclude_request_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute approved & pending WFH working days in the Monday-Sunday week containing `target_date`."""
    mon, sun = week_bounds(target_date)
    q = select(WfhRequest).where(
        WfhRequest.employee_id == emp.employee_id,
        WfhRequest.status.in_(("pending", "approved")),
        WfhRequest.start_date <= sun,
        WfhRequest.end_date >= mon,
    )
    if exclude_request_id:
        q = q.where(WfhRequest.request_id != exclude_request_id)
    rows = (await session.execute(q)).scalars().all()

    approved_days = 0.0
    pending_days = 0.0
    approved_dates: List[str] = []
    pending_dates: List[str] = []

    for r in rows:
        ov_s = max(r.start_date, mon)
        ov_e = min(r.end_date, sun)
        wdays = _iter_working_days(ov_s, ov_e, emp.office)
        if r.status == "approved":
            approved_days += float(len(wdays))
            approved_dates.extend(d.isoformat() for d in wdays)
        elif r.status == "pending":
            pending_days += float(len(wdays))
            pending_dates.extend(d.isoformat() for d in wdays)

    used_total = approved_days + pending_days
    remaining = max(0.0, float(WFH_WEEKLY_LIMIT) - used_total)
    return {
        "week_start": mon.isoformat(),
        "week_end": sun.isoformat(),
        "weekly_limit": WFH_WEEKLY_LIMIT,
        "approved_days": approved_days,
        "pending_days": pending_days,
        "used_or_reserved_days": used_total,
        "remaining_days": remaining,
        "approved_dates": sorted(set(approved_dates)),
        "pending_dates": sorted(set(pending_dates)),
        "policy_ref": "HR-02 §2.2",
    }


async def find_overlapping_wfh_requests(
    session,
    employee_id: str,
    start_date: date,
    end_date: date,
    *,
    exclude_request_id: Optional[str] = None,
) -> List[WfhRequest]:
    q = select(WfhRequest).where(
        WfhRequest.employee_id == employee_id,
        WfhRequest.status.in_(("pending", "approved")),
        WfhRequest.start_date <= end_date,
        WfhRequest.end_date >= start_date,
    )
    if exclude_request_id:
        q = q.where(WfhRequest.request_id != exclude_request_id)
    return list((await session.execute(q)).scalars().all())


async def _find_overlapping_leave_requests(
    session,
    employee_id: str,
    start_date: date,
    end_date: date,
) -> List[LeaveRequest]:
    q = select(LeaveRequest).where(
        LeaveRequest.employee_id == employee_id,
        LeaveRequest.status.in_(("pending", "approved")),
        LeaveRequest.start_date <= end_date,
        LeaveRequest.end_date >= start_date,
    )
    return list((await session.execute(q)).scalars().all())


def _required_approvers_for_wfh(role: str, *, extended: bool) -> List[str]:
    r = (role or "employee").strip().lower()
    if r == "hr_admin":
        return ["direct_record"]
    if r == "dept_hr":
        return ["hr_admin"]
    if r == "manager":
        return ["dept_hr", "hr_admin"] if extended else ["dept_hr"]
    return ["manager", "dept_hr"] if extended else ["manager"]


async def _evaluate_wfh_in_session(
    session,
    emp: User,
    *,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    request_type: str = "routine",
    reason: str = "",
    exclude_request_id: Optional[str] = None,
    is_approval_recheck: bool = False,
) -> Dict[str, Any]:
    """Single deterministic WFH validator shared by eligibility, submission, and approval."""
    ref_today = reference_today()
    checks: List[Dict[str, Any]] = []
    failed: List[str] = []
    warnings: List[str] = []

    if not emp.is_active or emp.employment_status == "inactive":
        failed.append("Employee account is inactive and cannot request WFH.")
        return {
            "eligible": False,
            "eligibility_status": "not_eligible",
            "checks": checks,
            "failed_reasons": failed,
            "warnings": warnings,
        }

    if emp.employment_status == "pending_onboarding":
        failed.append("Employee HR onboarding is pending; employment and remote-compatibility status are not configured.")
        return {
            "eligible": False,
            "eligibility_status": "insufficient_information",
            "checks": checks,
            "failed_reasons": failed,
            "warnings": warnings,
        }

    # Base HR-02 §2.1 eligibility
    perm_ok = emp.employment_type == "permanent"
    conf_ok = emp.employment_status in ("confirmed", "not_applicable") and emp.probation_status in ("completed", "not_applicable")
    rem_ok = bool(emp.remote_compatible)

    checks.append({
        "name": "permanent_employee",
        "passed": perm_ok,
        "detail": f"Employment type is '{emp.employment_type}' (routine WFH requires permanent employee per HR-02 §2.1).",
        "policy_ref": "HR-02 §2.1",
    })
    checks.append({
        "name": "probation_completed",
        "passed": conf_ok,
        "detail": f"Employment status '{emp.employment_status}', probation '{emp.probation_status}' (HR-02 §2.1; HR-05 §5.3).",
        "policy_ref": "HR-02 §2.1; HR-05 §5.3",
    })
    checks.append({
        "name": "remote_compatible_role",
        "passed": rem_ok,
        "detail": f"Role remote_compatible = {rem_ok} (on-site roles are ineligible for routine WFH per HR-02 §2.1).",
        "policy_ref": "HR-02 §2.1",
    })

    if not perm_ok:
        failed.append(f"Employment type '{emp.employment_type}' is not eligible for routine WFH (HR-02 §2.1 requires permanent employee).")
    if not conf_ok:
        failed.append(f"Employees on probation or unconfirmed status ('{emp.employment_status}' / '{emp.probation_status}') are not eligible for routine WFH (HR-02 §2.1; HR-05 §5.3).")
    if not rem_ok:
        failed.append("This role is marked as not remote-compatible and is ineligible for routine WFH (HR-02 §2.1).")

    # Date checks
    working_days_list: List[date] = []
    holiday_info: Optional[Dict[str, Any]] = None
    weekly_breakdown: List[Dict[str, Any]] = []
    effective_type = request_type
    needs_extended = request_type == "extended"

    if start_date:
        s_d = start_date
        e_d = end_date or start_date
        if e_d < s_d:
            failed.append("start_date cannot be after end_date.")
        else:
            if not is_approval_recheck and s_d < ref_today:
                failed.append(
                    f"Retroactive WFH is not allowed: start date {s_d.isoformat()} is before today ({ref_today.isoformat()})."
                )
            holiday_info = calculate_working_days(s_d, e_d, office=emp.office)
            working_days_list = _iter_working_days(s_d, e_d, emp.office)
            if not working_days_list:
                hols = holiday_info.get("excluded_holidays", [])
                detail = (
                    "Selected date(s) fall on office holiday(s): " + ", ".join(f"{h['date']} ({h['name']})" for h in hols)
                    if hols
                    else "Selected date(s) fall entirely on a weekend (Saturday/Sunday)."
                )
                checks.append({
                    "name": "office_holiday_or_weekend",
                    "passed": False,
                    "detail": detail + " (HR-12 §12.4, §12.6).",
                    "policy_ref": "HR-12 §12.4, §12.6",
                })
                failed.append(detail + " Routine WFH is not needed on weekends or office holidays.")
            else:
                checks.append({
                    "name": "office_holiday_or_weekend",
                    "passed": True,
                    "detail": f"{len(working_days_list)} scheduled working day(s) in range for {emp.office or 'company'} office.",
                    "policy_ref": "HR-12 §12.6",
                })

            # Advance notice rule (HR-02 §2.3)
            if not is_approval_recheck and working_days_list and s_d >= ref_today:
                notice_wd = working_days_notice_between(ref_today, s_d, office=emp.office)
                if request_type == "routine" and notice_wd < 1:
                    failed.append(
                        "Regular (routine) WFH requires at least 1 working day's advance notice (HR-02 §2.3). "
                        "For an urgent same-day need, submit an Emergency WFH request before your shift with a reason."
                    )
                    checks.append({
                        "name": "advance_notice",
                        "passed": False,
                        "detail": f"Routine WFH requires >= 1 working day advance notice; got {notice_wd} (HR-02 §2.3).",
                        "policy_ref": "HR-02 §2.3",
                    })
                elif request_type == "emergency":
                    if s_d == ref_today:
                        warnings.append(
                            "Emergency same-day WFH: please notify your manager before your shift starts (HR-02 §2.3)."
                        )
                    checks.append({
                        "name": "advance_notice",
                        "passed": True,
                        "detail": "Emergency WFH permits same-day submission before shift with operational approval (HR-02 §2.3).",
                        "policy_ref": "HR-02 §2.3",
                    })
                else:
                    checks.append({
                        "name": "advance_notice",
                        "passed": True,
                        "detail": f"{notice_wd} working day(s) advance notice provided (HR-02 §2.3).",
                        "policy_ref": "HR-02 §2.3",
                    })

            # Duplicate WFH overlap
            dup_wfh = await find_overlapping_wfh_requests(
                session, emp.employee_id, s_d, e_d, exclude_request_id=exclude_request_id
            )
            if dup_wfh:
                desc = ", ".join(f"{r.request_id} ({r.start_date.isoformat()} to {r.end_date.isoformat()}, {r.status})" for r in dup_wfh)
                failed.append(f"Overlapping WFH request already exists: {desc}.")
                checks.append({
                    "name": "duplicate_wfh",
                    "passed": False,
                    "detail": f"Conflicts with existing WFH request(s): {desc}.",
                    "policy_ref": "HR-02 §2.10",
                })

            # Cross-module Leave overlap (full-day WFH conflicts with full- or half-day leave)
            ov_leaves = await _find_overlapping_leave_requests(session, emp.employee_id, s_d, e_d)
            if ov_leaves:
                desc = ", ".join(
                    f"{lv.request_id} ({lv.leave_type} {lv.start_date.isoformat()} to {lv.end_date.isoformat()}, "
                    f"{lv.working_days}d, {lv.status})"
                    for lv in ov_leaves
                )
                failed.append(
                    f"WFH conflicts with existing leave request(s): {desc}. "
                    "Full-day WFH cannot overlap pending or approved leave (including half-day leave). "
                    "Please cancel or adjust the leave request first."
                )
                checks.append({
                    "name": "leave_conflict",
                    "passed": False,
                    "detail": f"Overlaps leave request(s): {desc}.",
                    "policy_ref": "HR-02 §2.5",
                })
            else:
                checks.append({
                    "name": "leave_conflict",
                    "passed": True,
                    "detail": "No conflicting pending or approved leave requests found.",
                    "policy_ref": "HR-02 §2.5",
                })

            # Weekly limit check per Monday-Sunday week across multi-week spans
            if working_days_list:
                weeks_map: Dict[date, List[date]] = {}
                for wd in working_days_list:
                    mon, _ = week_bounds(wd)
                    weeks_map.setdefault(mon, []).append(wd)

                for mon, req_days_in_week in sorted(weeks_map.items()):
                    usage = await _weekly_usage_for_range(
                        session, emp, mon, exclude_request_id=exclude_request_id
                    )
                    projected = usage["used_or_reserved_days"] + float(len(req_days_in_week))
                    wk_info = {
                        **usage,
                        "requested_days_in_week": float(len(req_days_in_week)),
                        "projected_total_days": projected,
                    }
                    weekly_breakdown.append(wk_info)

                    if projected > WFH_WEEKLY_LIMIT:
                        if effective_type == "extended":
                            needs_extended = True
                            checks.append({
                                "name": f"weekly_limit_{mon.isoformat()}",
                                "passed": True,
                                "detail": (
                                    f"Week {mon.isoformat()}–{usage['week_end']}: projected {projected:g} day(s) "
                                    f"exceeds routine limit of {WFH_WEEKLY_LIMIT} — handled via HR-02 §2.4 Extended Remote Work approval."
                                ),
                                "policy_ref": "HR-02 §2.4",
                            })
                        else:
                            failed.append(
                                f"Weekly routine WFH limit reached for week {mon.isoformat()} to {usage['week_end']}: "
                                f"limit is {WFH_WEEKLY_LIMIT} days, you already have {usage['approved_days']:g} approved "
                                f"and {usage['pending_days']:g} pending ({usage['remaining_days']:g} remaining). "
                                "A 3rd remote day requires an Extended Remote Work exception with written business justification "
                                "and two-stage approval (HR-02 §2.4)."
                            )
                            checks.append({
                                "name": f"weekly_limit_{mon.isoformat()}",
                                "passed": False,
                                "detail": (
                                    f"Week {mon.isoformat()}–{usage['week_end']}: "
                                    f"{usage['approved_days']:g} approved + {usage['pending_days']:g} pending + "
                                    f"{len(req_days_in_week)} requested > {WFH_WEEKLY_LIMIT} limit."
                                ),
                                "policy_ref": "HR-02 §2.2, §2.4, §2.10",
                            })
                    else:
                        checks.append({
                            "name": f"weekly_limit_{mon.isoformat()}",
                            "passed": True,
                            "detail": (
                                f"Week {mon.isoformat()}–{usage['week_end']}: "
                                f"{projected:g}/{WFH_WEEKLY_LIMIT} day(s) used/reserved (within limit)."
                            ),
                            "policy_ref": "HR-02 §2.2",
                        })

            if effective_type == "extended" and not is_approval_recheck and len((reason or "").strip()) < 10:
                failed.append(
                    "Extended remote work (HR-02 §2.4) requires a written business justification (at least 10 characters)."
                )
    else:
        # General check without specific date: show current week's usage
        weekly_breakdown.append(await _weekly_usage_for_range(session, emp, ref_today))

    approvers = _required_approvers_for_wfh(emp.role, extended=needs_extended)
    eligible = len(failed) == 0
    return {
        "eligible": eligible,
        "eligibility_status": "eligible" if eligible else "not_eligible",
        "employee_id": emp.employee_id,
        "employee_name": emp.name,
        "office": emp.office,
        "employment_type": emp.employment_type,
        "employment_status": emp.employment_status,
        "probation_status": emp.probation_status,
        "remote_compatible": bool(emp.remote_compatible),
        "request_type": effective_type,
        "start_date": start_date.isoformat() if start_date else None,
        "end_date": (end_date or start_date).isoformat() if start_date else None,
        "working_days": float(len(working_days_list)) if start_date else None,
        "weekly_limit": WFH_WEEKLY_LIMIT,
        "weekly_usage": weekly_breakdown,
        "working_days_breakdown": holiday_info,
        "required_approvers": approvers,
        "extended_approval": needs_extended,
        "checks": checks,
        "failed_reasons": failed,
        "warnings": warnings,
        "policy_note": "Full-day WFH only. WFH is working time, not leave (EL/SL/CL balances are unaffected).",
    }


# --------------------------------------------------------------------------
# Read APIs (shared by REST + MCP)
# --------------------------------------------------------------------------


async def get_wfh_eligibility(
    actor_id: str,
    *,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    request_type: str = "routine",
    target_employee: Optional[str] = None,
) -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}
        target = actor
        if target_employee and target_employee.strip().lower() not in ("me", "myself", "self", actor.employee_id.lower(), actor.name.lower()):
            if actor.role == "employee":
                return {"unauthorized": True, "error": "Employees can only view their own WFH eligibility."}
            from db.user_repository import resolve_user
            m, _ = await resolve_user(session, target_employee, actor)
            if not m:
                return {"error": f"Employee '{target_employee}' not found."}
            if actor.role == "manager" and m.manager_id != actor.employee_id and m.id != actor.id:
                return {"unauthorized": True, "error": "Managers can only view direct reports' WFH eligibility."}
            if actor.role == "dept_hr":
                dids = await _dept_hr_dept_ids(session, actor)
                if m.id != actor.id and m.department_id not in dids:
                    return {"unauthorized": True, "error": "Department HR can only view assigned department employees."}
            target = m
        try:
            rtype = _normalize_wfh_type(request_type)
        except ValueError as exc:
            return {"error": str(exc)}
        return await _evaluate_wfh_in_session(
            session, target, start_date=start_date, end_date=end_date, request_type=rtype
        )


async def get_wfh_usage(
    actor_id: str,
    *,
    week_of: Optional[date] = None,
    target_employee: Optional[str] = None,
) -> Dict[str, Any]:
    target_d = week_of or reference_today()
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}
        target = actor
        if target_employee and target_employee.strip().lower() not in ("me", "myself", "self", actor.employee_id.lower(), actor.name.lower()):
            if actor.role == "employee":
                return {"unauthorized": True, "error": "Employees can only view their own WFH usage."}
            from db.user_repository import resolve_user
            m, _ = await resolve_user(session, target_employee, actor)
            if not m:
                return {"error": f"Employee '{target_employee}' not found."}
            if actor.role == "manager" and m.manager_id != actor.employee_id and m.id != actor.id:
                return {"unauthorized": True, "error": "Managers can only view direct reports' WFH usage."}
            if actor.role == "dept_hr":
                dids = await _dept_hr_dept_ids(session, actor)
                if m.id != actor.id and m.department_id not in dids:
                    return {"unauthorized": True, "error": "Department HR can only view assigned department employees."}
            target = m
        usage = await _weekly_usage_for_range(session, target, target_d)
        usage["employee_id"] = target.employee_id
        usage["employee_name"] = target.name
        return usage


async def get_wfh_requests(
    actor_id: str,
    *,
    scope: str = "mine",
    status: Optional[str] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    employee: Optional[str] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}

        sc = (scope or "mine").strip().lower()
        q = select(WfhRequest)

        if sc == "mine":
            q = q.where(WfhRequest.employee_id == actor.employee_id)
        elif sc == "approvals":
            if actor.role == "employee":
                return {"unauthorized": True, "error": "Employees do not have a WFH approval queue."}
            conds = []
            if actor.role == "manager":
                conds.append(and_(WfhRequest.approval_stage == "pending_manager", WfhRequest.manager_id == actor.employee_id))
            elif actor.role == "dept_hr":
                dids = await _dept_hr_dept_ids(session, actor)
                if dids:
                    conds.append(and_(WfhRequest.approval_stage == "pending_dept_hr", WfhRequest.department_id.in_(dids)))
            elif actor.role == "hr_admin":
                conds.append(WfhRequest.approval_stage == "pending_hr_admin")
            if not conds:
                return {"scope": sc, "count": 0, "requests": []}
            q = q.where(WfhRequest.status == "pending", or_(*conds))
        elif sc in ("team", "all"):
            if actor.role == "employee":
                return {"unauthorized": True, "error": "Employees can only view their own WFH requests."}
            if actor.role == "manager":
                dr_eids = (
                    await session.execute(select(User.employee_id).where(User.manager_id == actor.employee_id))
                ).scalars().all()
                q = q.where(WfhRequest.employee_id.in_(list(dr_eids) + [actor.employee_id]))
            elif actor.role == "dept_hr":
                dids = await _dept_hr_dept_ids(session, actor)
                q = q.where(
                    or_(
                        WfhRequest.employee_id == actor.employee_id,
                        WfhRequest.department_id.in_(dids) if dids else False,
                    )
                )
            # hr_admin sees org-wide
        else:
            return {"error": f"Unknown scope '{scope}'. Use mine, approvals, or team."}

        if employee:
            from db.user_repository import resolve_user
            m, _ = await resolve_user(session, employee, actor)
            if not m:
                return {"error": f"Employee '{employee}' not found."}
            if actor.role == "employee" and m.id != actor.id:
                return {"unauthorized": True, "error": "Employees can only view their own WFH requests."}
            q = q.where(WfhRequest.employee_id == m.employee_id)

        if status:
            st = status.strip().lower()
            if st in ("pending", "approved", "rejected", "cancelled"):
                q = q.where(WfhRequest.status == st)
        if start_date:
            q = q.where(WfhRequest.end_date >= start_date)
        if end_date:
            q = q.where(WfhRequest.start_date <= end_date)

        rows = (await session.execute(q.order_by(WfhRequest.created_at.desc()).limit(limit))).scalars().all()
        eids = set()
        for r in rows:
            eids.update({r.employee_id, r.manager_id, r.hr_approver_id, r.admin_approver_id})
        umap = await _users_by_eids(session, eids)
        return {"scope": sc, "count": len(rows), "requests": [_serialize_wfh(r, umap) for r in rows]}


# --------------------------------------------------------------------------
# Core Transactional Write Operations
# --------------------------------------------------------------------------


async def submit_wfh_request(
    actor_id: str,
    *,
    start_date: date,
    end_date: Optional[date] = None,
    request_type: str = "routine",
    reason: str = "",
) -> Dict[str, Any]:
    """Create a validated WFH request (or direct audited record for hr_admin)."""
    e_date = end_date or start_date
    try:
        rtype = _normalize_wfh_type(request_type)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    async with get_session() as session:
        # Row-level lock on applicant prevents concurrent double-booking past the 2-day limit
        emp = (
            await session.execute(select(User).where(User.id == actor_id).with_for_update())
        ).scalar_one_or_none()
        if not emp or not emp.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}

        check = await _evaluate_wfh_in_session(
            session, emp, start_date=start_date, end_date=e_date, request_type=rtype, reason=reason
        )
        if not check["eligible"]:
            return {"ok": False, "error": " ".join(check["failed_reasons"]), "checks": check["checks"]}

        rid = await _next_wfh_id(session, start_date.year)
        hr_user = await _find_dept_hr(session, emp.department_id)
        adm_user = await _find_hr_admin(session)
        extended = bool(check["extended_approval"])
        working_days = float(check["working_days"] or 0.0)

        if emp.role == "hr_admin":
            req = WfhRequest(
                request_id=rid,
                employee_id=emp.employee_id,
                applicant_role=emp.role,
                department_id=emp.department_id,
                start_date=start_date,
                end_date=e_date,
                working_days=working_days,
                request_type=rtype,
                reason=(reason or "").strip(),
                status="approved",
                approval_stage="completed",
                admin_decision="recorded",
                admin_decided_by=emp.employee_id,
                admin_decided_at=_utc_now(),
                admin_remarks="Direct validated HR Admin WFH recording.",
                submitted_date=reference_today(),
            )
            session.add(req)
            await session.flush()
            await session.refresh(req)
            _audit(
                session,
                actor_user_id=emp.id,
                target_user_id=emp.id,
                department_id=emp.department_id,
                request_id=rid,
                action="wfh_admin_recorded",
                changes={"start_date": start_date.isoformat(), "end_date": e_date.isoformat(), "type": rtype, "days": working_days},
            )
            umap = {emp.employee_id: emp}
            return {"ok": True, "request": _serialize_wfh(req, umap), "warnings": check["warnings"]}

        # Determine initial approval stage & reviewer
        if emp.role == "employee":
            if not emp.manager_id:
                return {"ok": False, "error": "No reporting manager is assigned to your account. Contact Department HR."}
            mgr = (
                await session.execute(select(User).where(User.employee_id == emp.manager_id, User.is_active.is_(True)))
            ).scalar_one_or_none()
            if not mgr:
                return {"ok": False, "error": "Your assigned reporting manager is inactive or missing. Contact Department HR."}
            if extended and not hr_user:
                return {"ok": False, "error": "No active Department HR is assigned to your department for extended WFH approval."}
            stage = "pending_manager"
            first_reviewer = mgr
            hr_eid = hr_user.employee_id if (extended and hr_user) else None
            adm_eid = None
            mgr_eid = mgr.employee_id
        elif emp.role == "manager":
            if not hr_user:
                return {"ok": False, "error": "No active Department HR is assigned to your department."}
            stage = "pending_dept_hr"
            first_reviewer = hr_user
            mgr_eid = None
            hr_eid = hr_user.employee_id
            adm_eid = adm_user.employee_id if (extended and adm_user) else None
        elif emp.role == "dept_hr":
            if not adm_user:
                return {"ok": False, "error": "No active HR Admin is available to approve your WFH request."}
            stage = "pending_hr_admin"
            first_reviewer = adm_user
            mgr_eid = None
            hr_eid = None
            adm_eid = adm_user.employee_id
        else:
            return {"ok": False, "error": f"Unsupported applicant role '{emp.role}'."}

        req = WfhRequest(
            request_id=rid,
            employee_id=emp.employee_id,
            applicant_role=emp.role,
            department_id=emp.department_id,
            manager_id=mgr_eid,
            hr_approver_id=hr_eid,
            admin_approver_id=adm_eid,
            start_date=start_date,
            end_date=e_date,
            working_days=working_days,
            request_type=rtype,
            reason=(reason or "").strip(),
            status="pending",
            approval_stage=stage,
            submitted_date=reference_today(),
        )
        session.add(req)
        await session.flush()

        _notify_dedup(
            session,
            user_id=first_reviewer.id,
            kind="wfh_submitted",
            title=f"WFH request {rid} from {emp.name}",
            body=(
                f"{emp.name} requested {rtype.title()} WFH for {start_date.isoformat()}"
                + (f" to {e_date.isoformat()}" if e_date != start_date else "")
                + f" ({working_days:g} working day(s)). Reason: {req.reason or 'Not specified'}."
            ),
            reference_id=rid,
            dedup_key=f"wfh_sub:{rid}:{first_reviewer.id}",
        )
        _audit(
            session,
            actor_user_id=emp.id,
            target_user_id=emp.id,
            department_id=emp.department_id,
            request_id=rid,
            action="wfh_submitted",
            changes={"start_date": start_date.isoformat(), "end_date": e_date.isoformat(), "type": rtype, "stage": stage},
        )
        umap = await _users_by_eids(session, {emp.employee_id, mgr_eid, hr_eid, adm_eid})
        return {"ok": True, "request": _serialize_wfh(req, umap), "warnings": check["warnings"]}


async def decide_wfh_request(
    actor_id: str,
    *,
    request_id: str,
    decision: str,  # approve | reject
    remarks: str = "",
) -> Dict[str, Any]:
    dec = (decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        return {"ok": False, "error": "Decision must be 'approve' or 'reject'."}
    if dec == "reject" and not (remarks or "").strip():
        return {"ok": False, "error": "A rejection reason is required when rejecting a WFH request."}

    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}

        req = (
            await session.execute(select(WfhRequest).where(WfhRequest.request_id == request_id).with_for_update())
        ).scalar_one_or_none()
        if not req:
            return {"ok": False, "error": f"WFH request '{request_id}' not found."}
        if req.status != "pending":
            return {"ok": False, "error": f"WFH request '{request_id}' is already {req.status}."}

        # Self-approval strictly prohibited
        if req.employee_id == actor.employee_id:
            return {"ok": False, "unauthorized": True, "error": "You cannot approve or reject your own WFH request."}

        emp = (
            await session.execute(select(User).where(User.employee_id == req.employee_id).with_for_update())
        ).scalar_one_or_none()
        if not emp:
            return {"ok": False, "error": "Applicant record not found."}

        # Strict stage & relationship authorization
        stage = req.approval_stage
        authorized = False
        if stage == "pending_manager" and actor.role == "manager" and req.manager_id == actor.employee_id:
            authorized = True
        elif stage == "pending_dept_hr" and actor.role == "dept_hr":
            dids = await _dept_hr_dept_ids(session, actor)
            if req.department_id in dids:
                authorized = True
        elif stage == "pending_hr_admin" and actor.role == "hr_admin":
            authorized = True

        if not authorized:
            return {
                "ok": False,
                "unauthorized": True,
                "error": f"You are not authorized to {dec} WFH request '{request_id}' at stage '{stage}'.",
            }

        now = _utc_now()
        clean_remarks = (remarks or "").strip()

        if dec == "reject":
            if stage == "pending_manager":
                req.manager_decision, req.manager_decided_by, req.manager_decided_at, req.manager_remarks = "rejected", actor.employee_id, now, clean_remarks
            elif stage == "pending_dept_hr":
                req.hr_decision, req.hr_decided_by, req.hr_decided_at, req.hr_remarks = "rejected", actor.employee_id, now, clean_remarks
            elif stage == "pending_hr_admin":
                req.admin_decision, req.admin_decided_by, req.admin_decided_at, req.admin_remarks = "rejected", actor.employee_id, now, clean_remarks
            req.status = "rejected"
            req.approval_stage = "rejected"
            await session.flush()
            await session.refresh(req)
            _notify_dedup(
                session,
                user_id=emp.id,
                kind="wfh_rejected",
                title=f"WFH request {req.request_id} rejected",
                body=f"Your WFH request for {req.start_date.isoformat()} was rejected by {actor.name}. Reason: {clean_remarks}",
                reference_id=req.request_id,
                dedup_key=f"wfh_rej:{req.request_id}:{actor.id}",
            )
            _audit(
                session,
                actor_user_id=actor.id,
                target_user_id=emp.id,
                department_id=req.department_id,
                request_id=req.request_id,
                action="wfh_rejected",
                changes={"stage": stage, "reason": clean_remarks},
            )
            umap = await _users_by_eids(session, {req.employee_id, req.manager_id, req.hr_approver_id, req.admin_approver_id})
            return {"ok": True, "request": _serialize_wfh(req, umap)}

        # Revalidate capacity & leave conflicts before approving
        recheck = await _evaluate_wfh_in_session(
            session,
            emp,
            start_date=req.start_date,
            end_date=req.end_date,
            request_type=req.request_type,
            reason=req.reason,
            exclude_request_id=req.request_id,
            is_approval_recheck=True,
        )
        if not recheck["eligible"]:
            return {
                "ok": False,
                "error": "Revalidation failed at approval time: " + " ".join(recheck["failed_reasons"]),
            }

        # Advance stage or finalize
        next_reviewer: Optional[User] = None
        if stage == "pending_manager":
            req.manager_decision, req.manager_decided_by, req.manager_decided_at, req.manager_remarks = "approved", actor.employee_id, now, clean_remarks
            if req.hr_approver_id:
                req.approval_stage = "pending_dept_hr"
                next_reviewer = (await session.execute(select(User).where(User.employee_id == req.hr_approver_id))).scalar_one_or_none()
            else:
                req.status = "approved"
                req.approval_stage = "completed"
        elif stage == "pending_dept_hr":
            req.hr_decision, req.hr_decided_by, req.hr_decided_at, req.hr_remarks = "approved", actor.employee_id, now, clean_remarks
            if req.admin_approver_id:
                req.approval_stage = "pending_hr_admin"
                next_reviewer = (await session.execute(select(User).where(User.employee_id == req.admin_approver_id))).scalar_one_or_none()
            else:
                req.status = "approved"
                req.approval_stage = "completed"
        elif stage == "pending_hr_admin":
            req.admin_decision, req.admin_decided_by, req.admin_decided_at, req.admin_remarks = "approved", actor.employee_id, now, clean_remarks
            req.status = "approved"
            req.approval_stage = "completed"

        await session.flush()
        await session.refresh(req)

        if next_reviewer:
            _notify_dedup(
                session,
                user_id=next_reviewer.id,
                kind="wfh_stage_advanced",
                title=f"WFH request {req.request_id} awaits your approval",
                body=f"{emp.name}'s extended WFH ({req.start_date.isoformat()} to {req.end_date.isoformat()}) cleared Stage 1 and awaits your review.",
                reference_id=req.request_id,
                dedup_key=f"wfh_adv:{req.request_id}:{next_reviewer.id}",
            )
            _notify_dedup(
                session,
                user_id=emp.id,
                kind="wfh_stage_advanced",
                title=f"WFH request {req.request_id} moved to next approval stage",
                body=f"Approved by {actor.name}; now awaiting {next_reviewer.name}.",
                reference_id=req.request_id,
                dedup_key=f"wfh_adv_emp:{req.request_id}:{stage}",
            )
        else:
            _notify_dedup(
                session,
                user_id=emp.id,
                kind="wfh_approved",
                title=f"WFH request {req.request_id} approved",
                body=f"Your WFH request for {req.start_date.isoformat()}" + (f" to {req.end_date.isoformat()}" if req.end_date != req.start_date else "") + f" was approved by {actor.name}.",
                reference_id=req.request_id,
                dedup_key=f"wfh_app:{req.request_id}:{actor.id}",
            )

        _audit(
            session,
            actor_user_id=actor.id,
            target_user_id=emp.id,
            department_id=req.department_id,
            request_id=req.request_id,
            action="wfh_approved" if req.status == "approved" else "wfh_stage_approved",
            changes={"from_stage": stage, "to_stage": req.approval_stage, "status": req.status},
        )
        umap = await _users_by_eids(session, {req.employee_id, req.manager_id, req.hr_approver_id, req.admin_approver_id})
        return {"ok": True, "request": _serialize_wfh(req, umap)}


async def cancel_wfh_request(
    actor_id: str,
    *,
    request_id: str,
    reason: str = "",
) -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}

        req = (
            await session.execute(select(WfhRequest).where(WfhRequest.request_id == request_id).with_for_update())
        ).scalar_one_or_none()
        if not req:
            return {"ok": False, "error": f"WFH request '{request_id}' not found."}
        if req.status in ("rejected", "cancelled"):
            return {"ok": False, "error": f"WFH request '{request_id}' is already {req.status}."}

        is_owner = req.employee_id == actor.employee_id
        is_mgr = actor.role == "manager" and req.manager_id == actor.employee_id
        is_hr_admin = actor.role == "hr_admin"
        is_dhr = False
        if actor.role == "dept_hr":
            dids = await _dept_hr_dept_ids(session, actor)
            is_dhr = req.department_id in dids

        if not (is_owner or is_mgr or is_dhr or is_hr_admin):
            return {"ok": False, "unauthorized": True, "error": "You are not authorized to cancel this WFH request."}

        if req.status == "approved" and req.start_date < reference_today():
            return {"ok": False, "error": "Cannot cancel a past approved WFH day."}

        prev_status = req.status
        req.status = "cancelled"
        req.approval_stage = "cancelled"
        req.cancellation_reason = (reason or "").strip() or "Cancelled by user."
        await session.flush()
        await session.refresh(req)

        emp = (await session.execute(select(User).where(User.employee_id == req.employee_id))).scalar_one_or_none()
        if emp and not is_owner:
            _notify_dedup(
                session,
                user_id=emp.id,
                kind="wfh_cancelled",
                title=f"WFH request {req.request_id} cancelled",
                body=f"Your WFH request for {req.start_date.isoformat()} was cancelled by {actor.name}. Reason: {req.cancellation_reason}",
                reference_id=req.request_id,
                dedup_key=f"wfh_can:{req.request_id}:{actor.id}",
            )
        elif is_owner:
            # Notify the assigned reviewer(s) when an employee cancels their own pending/approved future WFH
            reviewer_eids = [e for e in (req.manager_id, req.hr_approver_id, req.admin_approver_id) if e and e != actor.employee_id]
            if reviewer_eids:
                rev_rows = (await session.execute(select(User).where(User.employee_id.in_(reviewer_eids), User.is_active.is_(True)))).scalars().all()
                for rv in rev_rows:
                    _notify_dedup(
                        session,
                        user_id=rv.id,
                        kind="wfh_cancelled",
                        title=f"WFH request {req.request_id} cancelled by {actor.name}",
                        body=f"{actor.name} cancelled their {prev_status} WFH request for {req.start_date.isoformat()}. Reason: {req.cancellation_reason}",
                        reference_id=req.request_id,
                        dedup_key=f"wfh_can_owner:{req.request_id}:{rv.id}",
                    )
        _audit(
            session,
            actor_user_id=actor.id,
            target_user_id=emp.id if emp else None,
            department_id=req.department_id,
            request_id=req.request_id,
            action="wfh_cancelled",
            changes={"prev_status": prev_status, "reason": req.cancellation_reason},
        )
        umap = await _users_by_eids(session, {req.employee_id, req.manager_id, req.hr_approver_id, req.admin_approver_id})
        return {"ok": True, "request": _serialize_wfh(req, umap)}


# --------------------------------------------------------------------------
# Confirmation-Gated MCP Prepare / Execute Wrappers
# --------------------------------------------------------------------------


async def prepare_wfh_application(
    actor_id: str,
    *,
    thread_id: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str] = None,
    request_type: Optional[str] = "routine",
    reason: str = "",
    raw_question: str = "",
) -> Dict[str, Any]:
    from core.timeutil import extract_date_range_from_text

    parsed_s = parse_date(start_date) if start_date else None
    parsed_e = parse_date(end_date) if end_date else None
    if not parsed_s and raw_question:
        nl = extract_date_range_from_text(raw_question)
        if nl and nl.get("ambiguous"):
            return {"ok": False, "error": nl.get("clarification") or "Please specify an exact date (YYYY-MM-DD)."}
        if nl and nl.get("start_date"):
            parsed_s = nl["start_date"]
            parsed_e = nl.get("end_date") or parsed_s
    if not parsed_s:
        return {"ok": False, "error": "Please specify the WFH date (e.g., tomorrow, this Friday, or YYYY-MM-DD)."}
    parsed_e = parsed_e or parsed_s

    low_q = (raw_question or "").lower()
    inferred_type = request_type or "routine"
    if not request_type or request_type == "routine":
        if any(w in low_q for w in ("emergency", "urgent")):
            inferred_type = "emergency"
        elif any(w in low_q for w in ("extended", "exception")):
            inferred_type = "extended"

    try:
        rtype = _normalize_wfh_type(inferred_type)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    async with get_session() as session:
        emp = await session.get(User, actor_id)
        if not emp or not emp.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        check = await _evaluate_wfh_in_session(
            session, emp, start_date=parsed_s, end_date=parsed_e, request_type=rtype, reason=reason
        )
    if not check["eligible"]:
        return {"ok": False, "error": " ".join(check["failed_reasons"])}

    payload = {
        "start_date": parsed_s.isoformat(),
        "end_date": parsed_e.isoformat(),
        "request_type": rtype,
        "reason": (reason or "").strip(),
    }
    warn_block = ("\n- **Note:** " + " ".join(check["warnings"])) if check["warnings"] else ""
    preview_text = (
        "### Work From Home Preview (Confirmation Required)\n"
        f"- **Date(s):** {parsed_s.isoformat()}" + (f" to {parsed_e.isoformat()}" if parsed_e != parsed_s else "") + "\n"
        f"- **Working day(s):** {check['working_days']:g} (full-day WFH; EL/SL/CL balances unchanged)\n"
        f"- **Category:** {rtype.title()}\n"
        f"- **Reason:** {payload['reason'] or 'Not specified'}\n"
        f"- **Approval route:** {' → '.join(check['required_approvers'])}{warn_block}\n\n"
        "No WFH request has been submitted yet. Reply **Confirm** to submit, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type="apply_wfh", payload=payload, preview_text=preview_text
    )
    return {
        "ok": True,
        "confirmation_id": conf["confirmation_id"],
        "action_type": "apply_wfh",
        "preview": payload,
        "preview_text": preview_text,
        "expires_at": conf["expires_at"],
    }


async def apply_wfh_tx(
    actor_id: str,
    *,
    start_date: str,
    end_date: Optional[str] = None,
    request_type: str = "routine",
    reason: str = "",
    confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    s_d = parse_date(start_date)
    e_d = parse_date(end_date) if end_date else s_d
    if not s_d:
        return {"error": "Invalid start_date."}
    payload = {
        "start_date": s_d.isoformat(),
        "end_date": (e_d or s_d).isoformat(),
        "request_type": _normalize_wfh_type(request_type),
        "reason": (reason or "").strip(),
    }
    check = await _consume_confirmation(actor_id, "apply_wfh", confirmation_id, payload)
    if not check.get("ok"):
        return check
    res = await submit_wfh_request(
        actor_id, start_date=s_d, end_date=e_d, request_type=payload["request_type"], reason=payload["reason"]
    )
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to submit WFH request.")}


async def prepare_wfh_decision(
    actor_id: str,
    *,
    action: str,  # approve_wfh | reject_wfh
    request_id: Optional[str],
    remarks: str = "",
    thread_id: Optional[str] = None,
) -> Dict[str, Any]:
    if not request_id:
        return {"ok": False, "error": "Please specify the WFH request ID (e.g., WFH-27001)."}
    if action == "reject_wfh" and not (remarks or "").strip():
        return {"ok": False, "error": "Please provide a reason for rejecting this WFH request."}
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        req = await session.get(WfhRequest, request_id)
        if not actor or not req:
            return {"ok": False, "error": f"WFH request '{request_id}' was not found."}
        if req.status != "pending":
            return {"ok": False, "error": f"WFH request '{request_id}' is already {req.status}."}
        if req.employee_id == actor.employee_id:
            return {"ok": False, "unauthorized": True, "error": "You cannot approve or reject your own WFH request."}
        stage = req.approval_stage
        ok_auth = (
            (stage == "pending_manager" and actor.role == "manager" and req.manager_id == actor.employee_id)
            or (stage == "pending_hr_admin" and actor.role == "hr_admin")
            or (stage == "pending_dept_hr" and actor.role == "dept_hr" and req.department_id in await _dept_hr_dept_ids(session, actor))
        )
        if not ok_auth:
            return {"ok": False, "unauthorized": True, "error": f"You are not authorized to act on '{request_id}' at stage '{stage}'."}
        emp = (await session.execute(select(User).where(User.employee_id == req.employee_id))).scalar_one_or_none()
        emp_name = emp.name if emp else req.employee_id

    payload = {"request_id": request_id, "remarks": (remarks or "").strip()}
    verb = "Approve" if action == "approve_wfh" else "Reject"
    preview_text = (
        f"### {verb} WFH Request Preview (Confirmation Required)\n"
        f"- **Request:** {request_id}\n"
        f"- **Employee:** {emp_name}\n"
        f"- **Date(s):** {req.start_date.isoformat()}" + (f" to {req.end_date.isoformat()}" if req.end_date != req.start_date else "") + "\n"
        f"- **Current stage:** {stage}\n"
        + (f"- **Reason/Remarks:** {payload['remarks']}\n" if payload["remarks"] else "")
        + "\nReply **Confirm** to proceed, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type=action, payload=payload, preview_text=preview_text
    )
    return {
        "ok": True,
        "confirmation_id": conf["confirmation_id"],
        "action_type": action,
        "preview": payload,
        "preview_text": preview_text,
        "expires_at": conf["expires_at"],
    }


async def decide_wfh_tx(
    actor_id: str,
    *,
    action: str,
    request_id: str,
    remarks: str = "",
    confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    payload = {"request_id": request_id, "remarks": (remarks or "").strip()}
    check = await _consume_confirmation(actor_id, action, confirmation_id, payload)
    if not check.get("ok"):
        return check
    res = await decide_wfh_request(
        actor_id, request_id=request_id, decision="approve" if action == "approve_wfh" else "reject", remarks=payload["remarks"]
    )
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to process WFH decision.")}


async def prepare_wfh_cancellation(
    actor_id: str,
    *,
    request_id: Optional[str],
    reason: str = "",
    thread_id: Optional[str] = None,
) -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor:
            return {"ok": False, "error": "Authenticated user not found."}
        if not request_id:
            # Resolve most recent cancellable personal WFH request
            rows = (
                await session.execute(
                    select(WfhRequest)
                    .where(
                        WfhRequest.employee_id == actor.employee_id,
                        WfhRequest.status.in_(("pending", "approved")),
                        WfhRequest.end_date >= reference_today(),
                    )
                    .order_by(WfhRequest.start_date.asc())
                )
            ).scalars().all()
            if not rows:
                return {"ok": False, "error": "You have no upcoming pending or approved WFH requests to cancel."}
            if len(rows) > 1:
                opts = "\n".join(f"- **{r.request_id}**: {r.start_date.isoformat()} ({r.status})" for r in rows[:6])
                return {"ok": False, "error": f"Multiple upcoming WFH requests found. Please specify the request ID:\n{opts}"}
            req = rows[0]
            request_id = req.request_id
        else:
            req = await session.get(WfhRequest, request_id)
            if not req:
                return {"ok": False, "error": f"WFH request '{request_id}' not found."}
        if req.status in ("rejected", "cancelled"):
            return {"ok": False, "error": f"WFH request '{request_id}' is already {req.status}."}

    payload = {"request_id": request_id, "reason": (reason or "").strip()}
    preview_text = (
        "### Cancel WFH Request Preview (Confirmation Required)\n"
        f"- **Request:** {request_id}\n"
        f"- **Date(s):** {req.start_date.isoformat()}" + (f" to {req.end_date.isoformat()}" if req.end_date != req.start_date else "") + "\n"
        f"- **Current status:** {req.status}\n"
        + (f"- **Reason:** {payload['reason']}\n" if payload["reason"] else "")
        + "\nReply **Confirm** to cancel this WFH request and free your weekly capacity, or **Cancel** to keep it."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type="cancel_wfh", payload=payload, preview_text=preview_text
    )
    return {
        "ok": True,
        "confirmation_id": conf["confirmation_id"],
        "action_type": "cancel_wfh",
        "preview": payload,
        "preview_text": preview_text,
        "expires_at": conf["expires_at"],
    }


async def cancel_wfh_tx(
    actor_id: str,
    *,
    request_id: str,
    reason: str = "",
    confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    payload = {"request_id": request_id, "reason": (reason or "").strip()}
    check = await _consume_confirmation(actor_id, "cancel_wfh", confirmation_id, payload)
    if not check.get("ok"):
        return check
    res = await cancel_wfh_request(actor_id, request_id=request_id, reason=payload["reason"])
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to cancel WFH request.")}
