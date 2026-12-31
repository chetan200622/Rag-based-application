"""
Transactional leave workflow services, role-specific approval matrix, single-use
confirmations, direct HR Admin leave recording, and targeted notifications (Phase D).

Approval Matrix:
  - employee : normal -> Manager -> Approved | extended (EL>5 or LWP) -> Manager -> Dept HR -> Approved
  - manager  : normal -> Dept HR -> Approved | extended (EL>5 or LWP) -> Dept HR -> HR Admin -> Approved
  - dept_hr  : all leave -> HR Admin -> Approved
  - hr_admin : Record My Leave -> validated direct leave recording + AuditLog (no self-approval)

All REST endpoints and FastMCP write tools share this single backend service layer.
"""
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from core.leave_policy import (
    calculate_working_days,
    is_extended_leave,
    is_valid_half_day_increment,
    required_notice_and_approval,
    working_days_notice_between,
)
from core.notifier import send_emails_in_background
from core.timeutil import extract_date_range_from_text, parse_date, reference_today
from db.leave_repository import (
    LeaveError,
    enrich_leave_requests,
    normalize_leave_type,
    serialize_balance,
)
from db.models import (
    AuditLog,
    Department,
    LeaveBalance,
    LeaveRequest,
    Notification,
    PendingActionConfirmation,
    User,
)
from db.session import get_session

SINGLE_HR_WARNING = (
    "Designated reviewer is currently unavailable or inactive; approval cannot advance until resolved."
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def canonical_payload_hash(user_id: str, action_type: str, payload: Dict[str, Any]) -> str:
    canonical = json.dumps(
        {"user_id": user_id, "action_type": action_type, "payload": payload},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Actor, Reviewer, Notification & Balance Helpers
# --------------------------------------------------------------------------


async def _get_active_actor(
    session: AsyncSession, actor_id: str, *, lock: bool = False
) -> User:
    if lock:
        actor_row = (
            await session.execute(select(User).where(User.id == actor_id).with_for_update())
        ).scalar_one_or_none()
    else:
        actor_row = await session.get(User, actor_id)
    if not actor_row or not actor_row.is_active or actor_row.employment_status == "inactive":
        raise LeaveError("Authenticated user not found or inactive.")
    if getattr(actor_row, "must_change_password", False):
        raise LeaveError("Unauthorized: you must change your temporary password before using leave workflows.")
    return actor_row


async def _add_leave_notification(
    session: AsyncSession,
    outbox: List[Tuple[str, str, str]],
    recipient: Optional[User],
    *,
    kind: str,
    title: str,
    body: str,
    request_id: str,
    dedup_key: str,
) -> bool:
    if not recipient or not recipient.is_active or recipient.employment_status == "inactive":
        return False
    existing = (
        await session.execute(
            select(Notification.id).where(
                Notification.user_id == recipient.id,
                Notification.dedup_key == dedup_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return False
    session.add(
        Notification(
            user_id=recipient.id,
            kind=kind,
            title=title,
            body=body,
            reference_id=request_id,
            dedup_key=dedup_key,
        )
    )
    outbox.append((recipient.email, title, body))
    return True


async def _next_leave_request_id(session: AsyncSession, start_date: date) -> str:
    """Generate a collision-free unique leave request ID using PostgreSQL sequence."""
    seq_val = int((await session.execute(text("SELECT nextval('leave_request_id_seq')"))).scalar_one())
    yr2 = start_date.year % 100
    while True:
        cand = f"LV-{yr2:02d}{seq_val:03d}"
        exists = (
            await session.execute(select(LeaveRequest.id).where(LeaveRequest.request_id == cand))
        ).scalar_one_or_none()
        if exists is None:
            return cand
        seq_val = int((await session.execute(text("SELECT nextval('leave_request_id_seq')"))).scalar_one())


async def _lock_paid_balance(
    session: AsyncSession,
    employee_id: str,
    leave_type: str,
    leave_year: int,
) -> LeaveBalance:
    bal = (
        await session.execute(
            select(LeaveBalance)
            .where(
                LeaveBalance.employee_id == employee_id,
                LeaveBalance.leave_year == leave_year,
                LeaveBalance.leave_type == leave_type,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not bal:
        raise LeaveError(
            f"No {leave_type} balance record exists for {employee_id} in {leave_year}."
        )
    return bal


async def _user_by_employee_id(session: AsyncSession, employee_id: Optional[str]) -> Optional[User]:
    if not employee_id:
        return None
    return (
        await session.execute(select(User).where(User.employee_id == employee_id))
    ).scalar_one_or_none()


async def _active_hr_admin(session: AsyncSession) -> Optional[User]:
    configured = (get_settings().admin_email or "").strip().lower()
    if configured:
        row = (
            await session.execute(
                select(User).where(
                    User.role == "hr_admin",
                    func.lower(User.email) == configured,
                    User.is_active.is_(True),
                    User.employment_status != "inactive",
                )
            )
        ).scalar_one_or_none()
        if row:
            return row
    return (
        await session.execute(
            select(User)
            .where(
                User.role == "hr_admin",
                User.is_active.is_(True),
                User.employment_status != "inactive",
            )
            .order_by(User.created_at.desc())
        )
    ).scalars().first()


async def _department_hr_for_dept(session: AsyncSession, department_id: Optional[str]) -> Optional[User]:
    if not department_id:
        return None
    dept = await session.get(Department, department_id)
    if not dept or not dept.is_active or not dept.hr_user_id:
        return None
    hr_user = await session.get(User, dept.hr_user_id)
    return hr_user


async def _serialize_one(
    session: AsyncSession, req: LeaveRequest, *, actor_row: Optional[User] = None
) -> Dict[str, Any]:
    items = await enrich_leave_requests(session, [req], actor_row=actor_row)
    return items[0]


# --------------------------------------------------------------------------
# Pending Confirmation Store (single-use, user + thread + payload bound)
# --------------------------------------------------------------------------


async def create_pending_confirmation(
    *,
    user_id: str,
    thread_id: Optional[str],
    action_type: str,
    payload: Dict[str, Any],
    preview_text: str,
) -> Dict[str, Any]:
    """Store a fresh pending confirmation and supersede any earlier pending one in the thread."""
    ttl = max(1, int(get_settings().confirmation_ttl_minutes or 15))
    expires_at = _utc_now() + timedelta(minutes=ttl)
    p_hash = canonical_payload_hash(user_id, action_type, payload)

    async with get_session() as session:
        q = select(PendingActionConfirmation).where(
            PendingActionConfirmation.user_id == user_id,
            PendingActionConfirmation.status == "pending",
        )
        if thread_id:
            q = q.where(PendingActionConfirmation.thread_id == thread_id)
        else:
            q = q.where(
                PendingActionConfirmation.thread_id.is_(None),
                PendingActionConfirmation.action_type == action_type,
            )
        old_rows = (await session.execute(q.with_for_update())).scalars().all()
        for row in old_rows:
            row.status = "cancelled"

        conf = PendingActionConfirmation(
            user_id=user_id,
            thread_id=thread_id,
            action_type=action_type,
            payload_json=payload,
            payload_hash=p_hash,
            preview_text=preview_text,
            status="pending",
            expires_at=expires_at,
        )
        session.add(conf)
        await session.flush()
        return {
            "confirmation_id": conf.id,
            "action_type": conf.action_type,
            "payload": conf.payload_json,
            "expires_at": conf.expires_at.isoformat(),
        }


async def get_thread_confirmation_state(
    user_id: str, thread_id: Optional[str]
) -> Dict[str, Any]:
    """Inspect latest/active confirmation for `(user_id, thread_id)` and expire stale rows."""
    if not thread_id:
        return {"pending": None, "latest": None}

    now = _utc_now()
    async with get_session() as session:
        rows = (
            await session.execute(
                select(PendingActionConfirmation)
                .where(
                    PendingActionConfirmation.user_id == user_id,
                    PendingActionConfirmation.thread_id == thread_id,
                )
                .order_by(PendingActionConfirmation.created_at.desc())
                .limit(5)
                .with_for_update()
            )
        ).scalars().all()

        pending_out = None
        for r in rows:
            if r.status == "pending" and r.expires_at <= now:
                r.status = "expired"
            elif r.status == "pending" and pending_out is None:
                pending_out = {
                    "confirmation_id": r.id,
                    "action_type": r.action_type,
                    "payload": r.payload_json,
                    "preview_text": r.preview_text,
                    "expires_at": r.expires_at.isoformat(),
                }

        latest = rows[0] if rows else None
        latest_out = (
            {
                "confirmation_id": latest.id,
                "action_type": latest.action_type,
                "status": latest.status,
                "payload": latest.payload_json,
                "result": latest.result_json,
            }
            if latest
            else None
        )
        return {"pending": pending_out, "latest": latest_out}


async def cancel_pending_confirmation(user_id: str, thread_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not thread_id:
        return None
    async with get_session() as session:
        rows = (
            await session.execute(
                select(PendingActionConfirmation)
                .where(
                    PendingActionConfirmation.user_id == user_id,
                    PendingActionConfirmation.thread_id == thread_id,
                    PendingActionConfirmation.status == "pending",
                )
                .with_for_update()
            )
        ).scalars().all()
        if not rows:
            return None
        for r in rows:
            r.status = "cancelled"
        return {"action_type": rows[0].action_type, "payload": rows[0].payload_json}


async def _lock_confirmation_precheck(
    session: AsyncSession,
    *,
    confirmation_id: Optional[str],
    rest_confirmed: bool,
    actor_user_id: str,
    action_type: str,
) -> Tuple[Optional[PendingActionConfirmation], Optional[Dict[str, Any]]]:
    """Lock confirmation row and reject missing/consumed/cancelled/expired tokens before state checks."""
    if not confirmation_id:
        if rest_confirmed:
            return None, None
        return None, {
            "error": "Explicit user confirmation is required before modifying leave records.",
            "confirmation_required": True,
        }

    conf = (
        await session.execute(
            select(PendingActionConfirmation)
            .where(PendingActionConfirmation.id == confirmation_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not conf or conf.user_id != actor_user_id or conf.action_type != action_type:
        return None, {"error": "Invalid confirmation token for this user or action."}

    if conf.status == "consumed":
        return None, {
            "error": "This action was already confirmed and executed; repeated execution is not permitted.",
            "duplicate_confirmation": True,
            "previous_result": conf.result_json,
        }
    if conf.status == "cancelled":
        return None, {"error": "This pending action was cancelled. Please submit a new request if needed."}
    if conf.status == "expired" or conf.expires_at <= _utc_now():
        conf.status = "expired"
        return None, {"error": "This confirmation has expired. Please start a fresh request.", "expired": True}

    return conf, None


def _verify_confirmation_hash(
    conf: Optional[PendingActionConfirmation],
    *,
    actor_user_id: str,
    action_type: str,
    expected_payload: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    if conf is None:
        return None
    expected_hash = canonical_payload_hash(actor_user_id, action_type, expected_payload)
    if conf.payload_hash != expected_hash:
        return {
            "error": "Confirmation parameters do not match the previewed action. Please generate a new preview."
        }
    return None


# --------------------------------------------------------------------------
# Shared Leave Rule Validation & NL Extraction
# --------------------------------------------------------------------------


def _extract_dates_and_type(
    *,
    leave_type: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    requested_days: Optional[float],
    raw_question: str,
) -> Dict[str, Any]:
    nl = extract_date_range_from_text(raw_question) if raw_question else None
    if nl and nl.get("ambiguous"):
        return {"error": nl.get("clarification") or "Please clarify the exact leave dates.", "needs_clarification": True}
    try:
        parsed_s = parse_date(start_date)
        parsed_e = parse_date(end_date)
    except ValueError as exc:
        return {"error": str(exc), "needs_clarification": True}

    if nl and nl.get("start_date"):
        parsed_s = nl["start_date"]
        parsed_e = nl["end_date"] or parsed_s
    if parsed_s and not parsed_e:
        parsed_e = parsed_s

    effective_requested_days = requested_days
    if raw_question:
        has_explicit_days = bool(
            re.search(
                r"\b(?:\d+(?:\.\d+)?\s*(?:working\s*)?days?|half[\s-]?day)\b",
                raw_question,
                re.IGNORECASE,
            )
        )
        if not has_explicit_days:
            effective_requested_days = None
        elif effective_requested_days is None and re.search(r"\bhalf[\s-]?day\b", raw_question, re.IGNORECASE):
            effective_requested_days = 0.5

    if not leave_type and raw_question:
        low_q = raw_question.lower()
        if re.search(r"\b(?:earned\s+leave|el)\b", low_q):
            leave_type = "EL"
        elif re.search(r"\b(?:sick\s+leave|medical\s+leave|sl)\b", low_q):
            leave_type = "SL"
        elif re.search(r"\b(?:casual\s+leave|cl)\b", low_q):
            leave_type = "CL"
        elif re.search(r"\b(?:leave\s+without\s+pay|unpaid\s+leave|lwp)\b", low_q):
            leave_type = "LWP"

    missing = []
    if not leave_type:
        missing.append("leave type (EL, SL, CL, or LWP)")
    if not parsed_s:
        missing.append("start and end date(s)")
    if missing:
        return {
            "error": f"Please specify the {' and '.join(missing)} before submitting.",
            "needs_clarification": True,
        }

    return {
        "leave_type": leave_type,
        "start_date": parsed_s,
        "end_date": parsed_e,
        "requested_days": effective_requested_days,
    }


async def _validate_common_leave_rules(
    session: AsyncSession,
    actor_row: User,
    *,
    leave_type: Optional[str],
    start_date_val: Optional[date],
    end_date_val: Optional[date],
    requested_days: Optional[float],
    reason: str,
    lock_records: bool = False,
) -> Dict[str, Any]:
    if actor_row.employment_status == "pending_onboarding" or not actor_row.joining_date:
        raise LeaveError("Your profile onboarding is incomplete. Contact HR to configure your joining date and balances.")

    norm_lt = normalize_leave_type(leave_type, allow_lwp=True)
    if not norm_lt:
        raise LeaveError("Leave type (EL, SL, CL, or LWP) is required.")
    if not start_date_val:
        raise LeaveError("Start date is required.")
    end_d = end_date_val or start_date_val
    if end_d < start_date_val:
        raise LeaveError("start_date cannot be after end_date.")
    if start_date_val.year != end_d.year:
        raise LeaveError("Cross-year leave requests must be split into separate calendar-year applications.")

    ref_today = reference_today()
    if start_date_val < ref_today and norm_lt != "SL":
        raise LeaveError(
            f"Start date {start_date_val.isoformat()} is in the past relative to {ref_today.isoformat()}."
        )

    calc = calculate_working_days(start_date_val, end_d, office=actor_row.office)
    calc_wd = calc["working_days"]
    if calc_wd <= 0:
        raise LeaveError(
            "Selected date range contains 0 scheduled working days (only weekends/office holidays)."
        )

    if requested_days is not None:
        req_d = float(requested_days)
        if not is_valid_half_day_increment(req_d):
            raise LeaveError("Requested leave days must be a positive multiple of 0.5 days (HR-01 §1.6).")
        if req_d == 0.5 and calc_wd == 1.0:
            effective_days = 0.5
        elif req_d != calc_wd:
            raise LeaveError(
                f"Requested {req_d} day(s) does not match {calc_wd} working day(s) between "
                f"{start_date_val.isoformat()} and {end_d.isoformat()}."
            )
        else:
            effective_days = calc_wd
    else:
        effective_days = calc_wd

    etype = actor_row.employment_type or "permanent"
    if etype == "intern" and norm_lt in ("EL", "SL"):
        raise LeaveError(f"Interns are not eligible for {norm_lt} under HR-01 §1.1 (CL only).")

    if norm_lt == "CL" and effective_days > 2.0:
        raise LeaveError("Casual Leave (CL) cannot exceed 2 consecutive working days per request (HR-01 §1.4).")

    notice_info = required_notice_and_approval(norm_lt, effective_days, applicant_role=actor_row.role)
    req_notice = notice_info.get("required_notice_working_days") or 0
    actual_notice = working_days_notice_between(ref_today, start_date_val, office=actor_row.office)

    if norm_lt == "EL" and actual_notice < req_notice:
        raise LeaveError(
            f"Insufficient advance notice: {actual_notice} working day(s) provided, "
            f"while EL of {effective_days} day(s) requires at least {req_notice} working day(s) (HR-01 §1.2)."
        )
    if norm_lt == "CL" and actual_notice < req_notice and not (reason or "").strip():
        raise LeaveError(
            "Same-day/urgent CL requires a brief reason per HR-01 §1.4 (routine CL needs >=1 working day notice)."
        )

    overlap_q = select(LeaveRequest).where(
        LeaveRequest.employee_id == actor_row.employee_id,
        LeaveRequest.status.in_(("pending", "approved")),
        LeaveRequest.start_date <= end_d,
        LeaveRequest.end_date >= start_date_val,
    )
    if lock_records:
        overlap_q = overlap_q.with_for_update()
    overlaps = (await session.execute(overlap_q)).scalars().all()
    if overlaps:
        desc = ", ".join(
            f"{o.request_id} ({o.leave_type} {o.start_date.isoformat()} to {o.end_date.isoformat()}, {o.status})"
            for o in overlaps
        )
        raise LeaveError(f"Requested dates overlap with existing leave request(s): {desc} (HR-11 §11.8).")

    # Cross-module conflict check: leave (including half-day) cannot silently overlap full-day WFH
    from db.models import WfhRequest as _WfhRequest
    wfh_ov_q = select(_WfhRequest).where(
        _WfhRequest.employee_id == actor_row.employee_id,
        _WfhRequest.status.in_(("pending", "approved")),
        _WfhRequest.start_date <= end_d,
        _WfhRequest.end_date >= start_date_val,
    )
    if lock_records:
        wfh_ov_q = wfh_ov_q.with_for_update()
    wfh_overlaps = (await session.execute(wfh_ov_q)).scalars().all()
    if wfh_overlaps:
        wdesc = ", ".join(
            f"{w.request_id} ({w.request_type} WFH {w.start_date.isoformat()} to {w.end_date.isoformat()}, {w.status})"
            for w in wfh_overlaps
        )
        half_note = " (Note: full-day WFH cannot overlap half-day leave either.)" if abs(effective_days - 0.5) < 1e-6 else ""
        raise LeaveError(
            f"Requested leave dates conflict with existing WFH request(s): {wdesc}.{half_note} "
            "No record was cancelled automatically — please cancel or adjust the WFH request first if you need leave on that date."
        )

    bal_row: Optional[LeaveBalance] = None
    rem_before: Optional[float] = None
    res_before: Optional[float] = None
    avail_before: Optional[float] = None
    projected_avail: Optional[float] = None

    if norm_lt in ("EL", "SL", "CL"):
        bal_q = select(LeaveBalance).where(
            LeaveBalance.employee_id == actor_row.employee_id,
            LeaveBalance.leave_year == start_date_val.year,
            LeaveBalance.leave_type == norm_lt,
        )
        if lock_records:
            bal_q = bal_q.with_for_update()
        bal_row = (await session.execute(bal_q)).scalar_one_or_none()
        if not bal_row:
            raise LeaveError(
                f"No {norm_lt} balance record found for {actor_row.employee_id} in {start_date_val.year}."
            )
        rem_before = float(bal_row.remaining_days)
        res_before = float(bal_row.reserved_days)
        avail_before = round(rem_before - res_before, 2)
        if avail_before < effective_days:
            raise LeaveError(
                f"Insufficient available {norm_lt} balance: {avail_before} days available "
                f"({rem_before} remaining - {res_before} reserved), {effective_days} requested. "
                "Balances cannot become negative; LWP may be requested separately (HR-01 §1.7)."
            )
        projected_avail = round(avail_before - effective_days, 2)
    elif norm_lt == "CO":
        from db.comp_off_service import _compute_balance_in_session
        co_bal = await _compute_balance_in_session(session, actor_row, as_of=end_d)
        avail_before = float(co_bal["available_days"])
        rem_before = float(co_bal["available_days"] + co_bal["reserved_days"])
        res_before = float(co_bal["reserved_days"])
        if avail_before + 1e-6 < effective_days:
            raise LeaveError(
                f"Insufficient unexpired Comp-off balance for leave ending {end_d.isoformat()}: "
                f"{avail_before} day(s) available, {effective_days} requested. "
                "Expired credits cannot be used (HR-03 §3.6)."
            )
        projected_avail = round(avail_before - effective_days, 2)

    return {
        "leave_type": norm_lt,
        "start_date": start_date_val,
        "end_date": end_d,
        "working_days": effective_days,
        "working_days_breakdown": calc,
        "balance_row": bal_row,
        "remaining_before": rem_before,
        "reserved_before": res_before,
        "available_before": avail_before,
        "projected_available": projected_avail,
        "medical_certificate_required": bool(norm_lt == "SL" and effective_days >= 3.0),
    }


# --------------------------------------------------------------------------
# Role-Specific Leave Submission (Employee / Manager / Department HR)
# --------------------------------------------------------------------------


async def _validate_application_in_session(
    session: AsyncSession,
    actor_row: User,
    *,
    leave_type: Optional[str],
    start_date_val: Optional[date],
    end_date_val: Optional[date],
    requested_days: Optional[float],
    reason: str,
    lock_records: bool = False,
) -> Dict[str, Any]:
    """Validate leave rules and resolve role-specific Stage 1/2 reviewers."""
    if actor_row.role == "hr_admin":
        raise LeaveError(
            "HR Admin does not submit self-approval leave requests; use 'Record My Leave' instead."
        )

    common = await _validate_common_leave_rules(
        session,
        actor_row,
        leave_type=leave_type,
        start_date_val=start_date_val,
        end_date_val=end_date_val,
        requested_days=requested_days,
        reason=reason,
        lock_records=lock_records,
    )
    extended = is_extended_leave(common["leave_type"], common["working_days"])

    mgr_user: Optional[User] = None
    dept_hr_user: Optional[User] = None
    admin_user: Optional[User] = None
    requires_two_stage = False
    initial_stage = "pending_manager"
    approver_levels: List[str] = []

    if actor_row.role == "employee":
        if not actor_row.department_id:
            raise LeaveError("Your employee account is not assigned to an active department.")
        dept = await session.get(Department, actor_row.department_id)
        if not dept or not dept.is_active:
            raise LeaveError("Your department is inactive or unavailable.")
        if not actor_row.manager_id:
            raise LeaveError("No reporting manager is assigned to your profile; leave cannot be submitted.")
        mgr_user = await _user_by_employee_id(session, actor_row.manager_id)
        if not mgr_user or not mgr_user.is_active or mgr_user.employment_status == "inactive":
            raise LeaveError(
                "Your assigned reporting manager is inactive or suspended; new leave requests are blocked until resolved."
            )
        if mgr_user.role != "manager" or mgr_user.department_id != actor_row.department_id:
            raise LeaveError("Reporting manager configuration is invalid for your department.")

        initial_stage = "pending_manager"
        approver_levels = ["manager"]
        if extended:
            dept_hr_user = await _department_hr_for_dept(session, actor_row.department_id)
            if not dept_hr_user or not dept_hr_user.is_active or dept_hr_user.employment_status == "inactive" or dept_hr_user.role != "dept_hr":
                raise LeaveError(
                    "Your department's assigned Department HR is unavailable or inactive; extended leave requiring Department HR approval cannot be submitted."
                )
            requires_two_stage = True
            approver_levels.append("dept_hr")

    elif actor_row.role == "manager":
        if not actor_row.department_id:
            raise LeaveError("Your manager account is not assigned to an active department.")
        dept_hr_user = await _department_hr_for_dept(session, actor_row.department_id)
        if not dept_hr_user or not dept_hr_user.is_active or dept_hr_user.employment_status == "inactive" or dept_hr_user.role != "dept_hr":
            raise LeaveError(
                "Your department's assigned Department HR is unavailable or inactive; manager leave cannot be submitted until resolved."
            )
        initial_stage = "pending_dept_hr"
        approver_levels = ["dept_hr"]
        if extended:
            admin_user = await _active_hr_admin(session)
            if not admin_user:
                raise LeaveError(
                    "No active HR Admin is available; extended manager leave requiring HR Admin review cannot be submitted."
                )
            requires_two_stage = True
            approver_levels.append("hr_admin")

    elif actor_row.role == "dept_hr":
        admin_user = await _active_hr_admin(session)
        if not admin_user:
            raise LeaveError("No active HR Admin is available to review Department HR leave requests.")
        initial_stage = "pending_hr_admin"
        requires_two_stage = False
        approver_levels = ["hr_admin"]
    else:
        raise LeaveError(f"Unsupported role '{actor_row.role}' for leave submission.")

    return {
        **common,
        "requires_hr_approval": requires_two_stage,
        "initial_stage": initial_stage,
        "approver_levels": approver_levels,
        "manager": mgr_user,
        "dept_hr": dept_hr_user,
        "hr_admin": admin_user,
    }


def _format_apply_preview(
    actor_row: User, validated: Dict[str, Any], reason: str
) -> str:
    lt = validated["leave_type"]
    s_d = validated["start_date"].isoformat()
    e_d = validated["end_date"].isoformat()
    wd = validated["working_days"]
    role_names = {"manager": "Reporting Manager", "dept_hr": "Department HR", "hr_admin": "HR Admin"}
    chain_parts = []
    for lv in validated["approver_levels"]:
        lbl = role_names.get(lv, lv)
        if lv == "manager" and validated.get("manager"):
            m = validated["manager"]
            lbl += f" ({m.name}, {m.employee_id})"
        elif lv == "dept_hr" and validated.get("dept_hr"):
            h = validated["dept_hr"]
            lbl += f" ({h.name}, {h.employee_id})"
        elif lv == "hr_admin" and validated.get("hr_admin"):
            a = validated["hr_admin"]
            lbl += f" ({a.name}, {a.employee_id})"
        chain_parts.append(lbl)
    levels = " -> ".join(chain_parts)

    lines = [
        "### Leave Application Preview (Confirmation Required)",
        f"- **Applicant:** {actor_row.name} ({actor_row.employee_id} · {actor_row.role})",
        f"- **Leave Type:** {lt}",
        f"- **Dates:** {s_d} to {e_d}",
        f"- **Calculated Working Days:** {wd}",
        f"- **Reason:** {reason.strip() if reason and reason.strip() else 'Not provided'}",
    ]
    if lt in ("EL", "SL", "CL"):
        lines.extend([
            f"- **Current Available Balance ({validated['start_date'].year}):** {validated['available_before']} days "
            f"(Remaining {validated['remaining_before']} - Reserved {validated['reserved_before']})",
            f"- **Projected Available Balance After Reservation:** {validated['projected_available']} days",
        ])
    else:
        lines.append("- **Balance Impact:** Unpaid leave (LWP); paid leave balances are not reserved or deducted.")
    lines.append(f"- **Required Approval Flow:** {levels}")
    if validated.get("medical_certificate_required"):
        lines.append("- **Policy Reminder (HR-01 §1.3):** Sick leave of >=3 days requires a medical certificate submitted privately to HR.")
    lines.append("\nNo request has been submitted yet. Reply **Confirm** to submit, or **Cancel** to discard.")
    return "\n".join(lines)


async def prepare_leave_application(
    actor_id: str,
    *,
    thread_id: Optional[str] = None,
    leave_type: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    requested_days: Optional[float] = None,
    reason: str = "",
    raw_question: str = "",
    target_employee: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate and prepare a confirmed-pending leave application preview without writing leave records."""
    async with get_session() as session:
        try:
            actor_row = await _get_active_actor(session, actor_id)
        except LeaveError as exc:
            return {"ok": False, "unauthorized": True, "error": str(exc)}

        if target_employee and target_employee.strip():
            low = target_employee.strip().lower().lstrip("@")
            if low not in ("me", "myself", "self", "i", "my", actor_row.employee_id.lower(), actor_row.name.lower()):
                return {
                    "ok": False,
                    "unauthorized": True,
                    "error": "Unauthorized: users cannot submit leave applications on behalf of another employee.",
                }

        if actor_row.role == "hr_admin":
            return await prepare_admin_leave_recording(
                actor_id,
                thread_id=thread_id,
                leave_type=leave_type,
                start_date=start_date,
                end_date=end_date,
                requested_days=requested_days,
                reason=reason,
                raw_question=raw_question,
            )

        extracted = _extract_dates_and_type(
            leave_type=leave_type,
            start_date=start_date,
            end_date=end_date,
            requested_days=requested_days,
            raw_question=raw_question,
        )
        if extracted.get("error"):
            return {"ok": False, **extracted}

        try:
            validated = await _validate_application_in_session(
                session,
                actor_row,
                leave_type=extracted["leave_type"],
                start_date_val=extracted["start_date"],
                end_date_val=extracted["end_date"],
                requested_days=extracted["requested_days"],
                reason=reason,
                lock_records=False,
            )
        except LeaveError as exc:
            return {"ok": False, "error": str(exc)}

    preview_payload = {
        "leave_type": validated["leave_type"],
        "start_date": validated["start_date"].isoformat(),
        "end_date": validated["end_date"].isoformat(),
        "working_days": validated["working_days"],
        "reason": (reason or "").strip(),
    }
    preview_text = _format_apply_preview(actor_row, validated, reason)
    conf = await create_pending_confirmation(
        user_id=actor_row.id,
        thread_id=thread_id,
        action_type="apply_leave",
        payload=preview_payload,
        preview_text=preview_text,
    )
    return {
        "ok": True,
        "action_type": "apply_leave",
        "confirmation_id": conf["confirmation_id"],
        "expires_at": conf["expires_at"],
        "preview": {
            **preview_payload,
            "employee_id": actor_row.employee_id,
            "employee_name": actor_row.name,
            "applicant_role": actor_row.role,
            "available_balance_before": validated["available_before"],
            "projected_available_balance": validated["projected_available"],
            "required_approvers": validated["approver_levels"],
        },
        "preview_text": preview_text,
    }


async def apply_leave_tx(
    actor: User,
    *,
    leave_type: str,
    start_date: date,
    end_date: date,
    working_days: Optional[float] = None,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    rest_confirmed: bool = False,
) -> Dict[str, Any]:
    """Execute leave submission atomically: revalidate, lock, reserve balance, insert request, notify Stage 1 reviewer."""
    outbox: List[Tuple[str, str, str]] = []

    async with get_session() as session:
        actor_row = await _get_active_actor(session, actor.id, lock=True)

        conf, err = await _lock_confirmation_precheck(
            session,
            confirmation_id=confirmation_id,
            rest_confirmed=rest_confirmed,
            actor_user_id=actor_row.id,
            action_type="apply_leave",
        )
        if err:
            return err

        validated = await _validate_application_in_session(
            session,
            actor_row,
            leave_type=leave_type,
            start_date_val=start_date,
            end_date_val=end_date,
            requested_days=working_days,
            reason=reason,
            lock_records=True,
        )
        expected_payload = {
            "leave_type": validated["leave_type"],
            "start_date": validated["start_date"].isoformat(),
            "end_date": validated["end_date"].isoformat(),
            "working_days": validated["working_days"],
            "reason": (reason or "").strip(),
        }
        hash_err = _verify_confirmation_hash(
            conf,
            actor_user_id=actor_row.id,
            action_type="apply_leave",
            expected_payload=expected_payload,
        )
        if hash_err:
            return hash_err

        bal_row: Optional[LeaveBalance] = validated["balance_row"]
        co_allocs = None
        if bal_row is not None:
            bal_row.reserved_days = round(float(bal_row.reserved_days) + validated["working_days"], 2)
            if bal_row.reserved_days > bal_row.remaining_days:
                raise LeaveError("Insufficient remaining leave balance for reservation.")
        elif validated["leave_type"] == "CO":
            from db.comp_off_service import reserve_comp_off_credits
            try:
                co_allocs = await reserve_comp_off_credits(
                    session, actor_row.employee_id,
                    days_needed=validated["working_days"], leave_end_date=validated["end_date"],
                )
            except ValueError as exc:
                raise LeaveError(str(exc))

        req_id = await _next_leave_request_id(session, validated["start_date"])
        mgr_user = validated.get("manager")
        dept_hr_user = validated.get("dept_hr")
        admin_user = validated.get("hr_admin")

        req = LeaveRequest(
            request_id=req_id,
            employee_id=actor_row.employee_id,
            applicant_role=actor_row.role,
            department_id=actor_row.department_id,
            manager_id=mgr_user.employee_id if mgr_user else None,
            hr_approver_id=dept_hr_user.employee_id if dept_hr_user else None,
            admin_approver_id=admin_user.employee_id if admin_user else None,
            leave_type=validated["leave_type"],
            start_date=validated["start_date"],
            end_date=validated["end_date"],
            working_days=validated["working_days"],
            reason=(reason or "").strip(),
            status="pending",
            requires_hr_approval=validated["requires_hr_approval"],
            approval_stage=validated["initial_stage"],
            comp_off_allocations=co_allocs,
            submitted_date=reference_today(),
        )
        session.add(req)
        await session.flush()

        # Notify ONLY the designated Stage 1 reviewer
        date_span = f"{req.start_date.isoformat()} to {req.end_date.isoformat()}"
        stage = validated["initial_stage"]
        if stage == "pending_manager" and mgr_user:
            await _add_leave_notification(
                session,
                outbox,
                mgr_user,
                kind="leave_submitted",
                title=f"Leave approval needed: {req.request_id}",
                body=(
                    f"{actor_row.name} ({actor_row.employee_id}) submitted {req.leave_type} "
                    f"for {req.working_days} working day(s) ({date_span}). Status: pending manager approval."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_submitted:{req.request_id}:{mgr_user.employee_id}",
            )
        elif stage == "pending_dept_hr" and dept_hr_user:
            await _add_leave_notification(
                session,
                outbox,
                dept_hr_user,
                kind="leave_stage_dept_hr",
                title=f"Department HR approval needed: {req.request_id}",
                body=(
                    f"Manager {actor_row.name} ({actor_row.employee_id}) submitted {req.leave_type} "
                    f"({date_span}, {req.working_days} days). Status: pending Department HR approval."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_submitted:{req.request_id}:{dept_hr_user.employee_id}",
            )
        elif stage == "pending_hr_admin" and admin_user:
            await _add_leave_notification(
                session,
                outbox,
                admin_user,
                kind="leave_stage_hr_admin",
                title=f"HR Admin approval needed: {req.request_id}",
                body=(
                    f"Department HR {actor_row.name} ({actor_row.employee_id}) submitted {req.leave_type} "
                    f"({date_span}, {req.working_days} days). Status: pending HR Admin approval."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_submitted:{req.request_id}:{admin_user.employee_id}",
            )

        await session.flush()
        await session.refresh(req)
        if bal_row is not None:
            await session.refresh(bal_row)

        result = {
            "submitted": True,
            "request": await _serialize_one(session, req, actor_row=actor_row),
            "balance": serialize_balance(bal_row) if bal_row else None,
        }
        if conf is not None:
            conf.status = "consumed"
            conf.consumed_at = _utc_now()
            conf.result_json = result

    send_emails_in_background(outbox)
    return result


# --------------------------------------------------------------------------
# HR Admin Direct Leave Recording ("Record My Leave" — Case F)
# --------------------------------------------------------------------------


async def prepare_admin_leave_recording(
    actor_id: str,
    *,
    thread_id: Optional[str] = None,
    leave_type: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    requested_days: Optional[float] = None,
    reason: str = "",
    raw_question: str = "",
    target_employee: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate and preview HR Admin's direct leave recording (no self-approval workflow)."""
    async with get_session() as session:
        try:
            actor_row = await _get_active_actor(session, actor_id)
        except LeaveError as exc:
            return {"ok": False, "unauthorized": True, "error": str(exc)}

        if actor_row.role != "hr_admin":
            return {
                "ok": False,
                "unauthorized": True,
                "error": "Unauthorized: only HR Admin can use Record My Leave.",
            }
        if target_employee and target_employee.strip():
            low = target_employee.strip().lower().lstrip("@")
            if low not in ("me", "myself", "self", "i", "my", actor_row.employee_id.lower(), actor_row.name.lower()):
                return {
                    "ok": False,
                    "unauthorized": True,
                    "error": "Unauthorized: Record My Leave applies only to the HR Admin's own leave.",
                }

        extracted = _extract_dates_and_type(
            leave_type=leave_type,
            start_date=start_date,
            end_date=end_date,
            requested_days=requested_days,
            raw_question=raw_question,
        )
        if extracted.get("error"):
            return {"ok": False, **extracted}

        try:
            validated = await _validate_common_leave_rules(
                session,
                actor_row,
                leave_type=extracted["leave_type"],
                start_date_val=extracted["start_date"],
                end_date_val=extracted["end_date"],
                requested_days=extracted["requested_days"],
                reason=reason,
                lock_records=False,
            )
        except LeaveError as exc:
            return {"ok": False, "error": str(exc)}

    lt = validated["leave_type"]
    payload = {
        "leave_type": lt,
        "start_date": validated["start_date"].isoformat(),
        "end_date": validated["end_date"].isoformat(),
        "working_days": validated["working_days"],
        "reason": (reason or "").strip(),
    }
    lines = [
        "### Record My Leave Preview — HR Admin (Confirmation Required)",
        f"- **HR Admin:** {actor_row.name} ({actor_row.employee_id})",
        f"- **Leave Type & Dates:** {lt} | {payload['start_date']} to {payload['end_date']} ({payload['working_days']} working day(s))",
        f"- **Reason:** {payload['reason'] or 'Not provided'}",
    ]
    if lt in ("EL", "SL", "CL"):
        lines.append(
            f"- **Balance Impact ({validated['start_date'].year}):** Available {validated['available_before']}d -> "
            f"{validated['projected_available']}d (deducted immediately without self-approval)"
        )
    else:
        lines.append("- **Balance Impact:** Unpaid leave (LWP); paid leave balances unchanged.")
    lines.append("- **Audit:** Action will be recorded in Audit History.")
    lines.append("\nNo record has been written yet. Reply **Confirm** to record leave, or **Cancel** to discard.")
    preview_text = "\n".join(lines)

    conf = await create_pending_confirmation(
        user_id=actor_row.id,
        thread_id=thread_id,
        action_type="record_admin_leave",
        payload=payload,
        preview_text=preview_text,
    )
    return {
        "ok": True,
        "action_type": "record_admin_leave",
        "confirmation_id": conf["confirmation_id"],
        "expires_at": conf["expires_at"],
        "preview": {
            **payload,
            "employee_id": actor_row.employee_id,
            "employee_name": actor_row.name,
            "available_balance_before": validated["available_before"],
            "projected_available_balance": validated["projected_available"],
            "required_approvers": ["direct_record"],
        },
        "preview_text": preview_text,
    }


async def record_admin_leave_tx(
    actor: User,
    *,
    leave_type: str,
    start_date: date,
    end_date: date,
    working_days: Optional[float] = None,
    reason: str = "",
    confirmation_id: Optional[str] = None,
    rest_confirmed: bool = False,
) -> Dict[str, Any]:
    """Direct audited leave recording for HR Admin (no self-approval workflow)."""
    async with get_session() as session:
        actor_row = await _get_active_actor(session, actor.id, lock=True)
        if actor_row.role != "hr_admin":
            raise LeaveError("Unauthorized: only HR Admin can record leave directly via Record My Leave.")

        conf, err = await _lock_confirmation_precheck(
            session,
            confirmation_id=confirmation_id,
            rest_confirmed=rest_confirmed,
            actor_user_id=actor_row.id,
            action_type="record_admin_leave",
        )
        if err:
            return err

        validated = await _validate_common_leave_rules(
            session,
            actor_row,
            leave_type=leave_type,
            start_date_val=start_date,
            end_date_val=end_date,
            requested_days=working_days,
            reason=reason,
            lock_records=True,
        )
        expected_payload = {
            "leave_type": validated["leave_type"],
            "start_date": validated["start_date"].isoformat(),
            "end_date": validated["end_date"].isoformat(),
            "working_days": validated["working_days"],
            "reason": (reason or "").strip(),
        }
        hash_err = _verify_confirmation_hash(
            conf,
            actor_user_id=actor_row.id,
            action_type="record_admin_leave",
            expected_payload=expected_payload,
        )
        if hash_err:
            return hash_err

        now = _utc_now()
        bal_row: Optional[LeaveBalance] = validated["balance_row"]
        rem_before = float(bal_row.remaining_days) if bal_row else None
        if bal_row is not None:
            days = float(validated["working_days"])
            bal_row.remaining_days = round(float(bal_row.remaining_days) - days, 2)
            if bal_row.used_days is not None:
                bal_row.used_days = round(float(bal_row.used_days) + days, 2)

        req_id = await _next_leave_request_id(session, validated["start_date"])
        req = LeaveRequest(
            request_id=req_id,
            employee_id=actor_row.employee_id,
            applicant_role="hr_admin",
            department_id=actor_row.department_id,
            admin_approver_id=actor_row.employee_id,
            leave_type=validated["leave_type"],
            start_date=validated["start_date"],
            end_date=validated["end_date"],
            working_days=validated["working_days"],
            reason=(reason or "").strip(),
            status="approved",
            requires_hr_approval=False,
            approval_stage="completed",
            admin_decision="recorded",
            admin_decided_by=actor_row.employee_id,
            admin_decided_at=now,
            admin_remarks="Direct leave recorded by HR Admin",
            submitted_date=reference_today(),
        )
        session.add(req)
        await session.flush()

        audit_changes: Dict[str, Any] = {
            "request_id": {"before": None, "after": req.request_id},
            "leave_type": {"before": None, "after": req.leave_type},
            "start_date": {"before": None, "after": req.start_date.isoformat()},
            "end_date": {"before": None, "after": req.end_date.isoformat()},
            "working_days": {"before": None, "after": req.working_days},
            "status": {"before": None, "after": "approved"},
        }
        if bal_row is not None:
            audit_changes["remaining_days"] = {
                "before": rem_before,
                "after": float(bal_row.remaining_days),
            }
        session.add(
            AuditLog(
                actor_user_id=actor_row.id,
                target_user_id=actor_row.id,
                target_department_id=actor_row.department_id,
                entity_type="leave_request",
                entity_id=req.request_id,
                action="admin_leave_recorded",
                changes=audit_changes,
            )
        )

        await session.flush()
        await session.refresh(req)
        if bal_row is not None:
            await session.refresh(bal_row)

        result = {
            "recorded": True,
            "finalized": True,
            "request": await _serialize_one(session, req, actor_row=actor_row),
            "balance": serialize_balance(bal_row) if bal_row else None,
        }
        if conf is not None:
            conf.status = "consumed"
            conf.consumed_at = now
            conf.result_json = result

    return result


# --------------------------------------------------------------------------
# Role-Specific Approval / Rejection / Cancellation Review
# --------------------------------------------------------------------------


async def _load_request_and_owner(
    session: AsyncSession, request_id: str, *, lock: bool = False
) -> Tuple[LeaveRequest, User, Optional[User]]:
    rid = (request_id or "").strip().upper()
    if not rid:
        raise LeaveError("Please specify a valid leave request ID (e.g. LV-27001).")
    q = select(LeaveRequest).where(func.upper(LeaveRequest.request_id) == rid)
    if lock:
        q = q.with_for_update()
    req = (await session.execute(q)).scalar_one_or_none()
    if not req:
        raise LeaveError(f"Leave request '{rid}' was not found.")
    owner = (
        await session.execute(select(User).where(User.employee_id == req.employee_id))
    ).scalar_one_or_none()
    if not owner:
        raise LeaveError(f"Applicant record for '{req.employee_id}' was not found.")
    mgr = None
    if req.manager_id:
        mgr = (
            await session.execute(select(User).where(User.employee_id == req.manager_id))
        ).scalar_one_or_none()
    return req, owner, mgr


async def _is_designated_dept_hr(
    session: AsyncSession, actor_row: User, req: LeaveRequest, owner: User
) -> bool:
    if actor_row.role != "dept_hr":
        return False
    if getattr(req, "hr_approver_id", None):
        return req.hr_approver_id == actor_row.employee_id
    dept_id = getattr(req, "department_id", None) or owner.department_id
    if not dept_id:
        return False
    dept = await session.get(Department, dept_id)
    return bool(dept and dept.is_active and dept.hr_user_id == actor_row.id)


async def _validate_decision_auth_and_stage(
    session: AsyncSession,
    actor_row: User,
    req: LeaveRequest,
    owner: User,
    *,
    action: str,
) -> str:
    """Validate stage and exact designated reviewer strictly against the 4-role matrix."""
    if req.employee_id == actor_row.employee_id:
        raise LeaveError(
            f"Unauthorized: employees and reviewers cannot {action} their own leave request ({req.request_id}, HR-11 §11.8)."
        )

    stage = req.approval_stage or "pending_manager"

    if req.status == "approved" and stage.startswith("cancellation_pending"):
        if stage == "cancellation_pending_manager":
            if actor_row.role == "manager" and actor_row.employee_id == req.manager_id:
                return stage
            raise LeaveError(
                f"Unauthorized: only the assigned reporting manager may {action} cancellation for {req.request_id}."
            )
        if stage == "cancellation_pending_dept_hr":
            if await _is_designated_dept_hr(session, actor_row, req, owner):
                return stage
            raise LeaveError(
                f"Unauthorized: only the assigned Department HR may {action} cancellation for {req.request_id}."
            )
        if stage == "cancellation_pending_hr_admin":
            if actor_row.role == "hr_admin" and (
                not getattr(req, "admin_approver_id", None)
                or req.admin_approver_id == actor_row.employee_id
            ):
                return stage
            raise LeaveError(
                f"Unauthorized: only HR Admin may {action} cancellation for {req.request_id}."
            )
        raise LeaveError(f"Unsupported cancellation stage '{stage}' on {req.request_id}.")

    if req.status == "approved":
        raise LeaveError(f"Leave request {req.request_id} has already been approved.")
    if req.status == "rejected":
        raise LeaveError(f"Leave request {req.request_id} has already been rejected.")
    if req.status == "cancelled":
        raise LeaveError(f"Leave request {req.request_id} has already been cancelled.")
    if req.status != "pending":
        raise LeaveError(f"Leave request {req.request_id} is in status '{req.status}'.")

    if stage == "pending_manager":
        if actor_row.role == "manager" and actor_row.employee_id == req.manager_id:
            return "pending_manager"
        if actor_row.role in ("dept_hr", "hr_admin"):
            raise LeaveError(
                f"Leave request {req.request_id} requires assigned reporting manager approval first and cannot be bypassed."
            )
        raise LeaveError(
            f"Unauthorized: only the assigned reporting manager may {action} leave request {req.request_id}."
        )

    if stage in ("pending_dept_hr", "pending_hr"):
        if getattr(req, "manager_decided_by", None) == actor_row.employee_id:
            raise LeaveError(
                "Unauthorized: the same reviewer cannot satisfy both approval stages on the same request."
            )
        if actor_row.role == "hr_admin":
            raise LeaveError(
                f"Leave request {req.request_id} is awaiting Department HR review and cannot be bypassed by HR Admin."
            )
        if actor_row.role != "dept_hr":
            raise LeaveError(
                f"Unauthorized: leave request {req.request_id} awaits Department HR review."
            )
        if not await _is_designated_dept_hr(session, actor_row, req, owner):
            raise LeaveError(
                f"Unauthorized: Department HR can only {action} requests within assigned departments."
            )
        return stage

    if stage == "pending_hr_admin":
        if (
            getattr(req, "manager_decided_by", None) == actor_row.employee_id
            or getattr(req, "hr_decided_by", None) == actor_row.employee_id
        ):
            raise LeaveError(
                "Unauthorized: the same reviewer cannot satisfy both approval stages on the same request."
            )
        if actor_row.role != "hr_admin":
            raise LeaveError(
                f"Unauthorized: leave request {req.request_id} awaits HR Admin approval."
            )
        if getattr(req, "admin_approver_id", None) and req.admin_approver_id != actor_row.employee_id:
            raise LeaveError(
                f"Unauthorized: leave request {req.request_id} is assigned to another HR Admin."
            )
        return "pending_hr_admin"

    raise LeaveError(f"Unsupported approval stage '{stage}' on {req.request_id}.")


async def _stage2_reviewer_check(
    session: AsyncSession, req: LeaveRequest, next_stage: str
) -> Optional[str]:
    """Return a clear warning string if Stage 2's designated reviewer is inactive/missing."""
    if next_stage == "pending_dept_hr":
        hr_u = await _user_by_employee_id(session, getattr(req, "hr_approver_id", None))
        if not hr_u:
            hr_u = await _department_hr_for_dept(session, getattr(req, "department_id", None))
        if not hr_u or not hr_u.is_active or hr_u.employment_status == "inactive":
            return (
                "Stage 2 Department HR reviewer is currently inactive or missing. "
                "Stage 1 can be recorded, but Stage 2 approval will remain blocked until an eligible Department HR is active."
            )
    elif next_stage == "pending_hr_admin":
        adm_u = await _user_by_employee_id(session, getattr(req, "admin_approver_id", None))
        if not adm_u:
            adm_u = await _active_hr_admin(session)
        if not adm_u or not adm_u.is_active or adm_u.employment_status == "inactive":
            return (
                "Stage 2 HR Admin reviewer is currently unavailable. "
                "Stage 1 can be recorded, but Stage 2 approval will remain blocked until an active HR Admin is available."
            )
    return None


async def prepare_leave_decision(
    actor_id: str,
    *,
    action: str,  # "approve_leave" | "reject_leave"
    request_id: Optional[str],
    remarks: str = "",
    thread_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate authorization & stage and store a single-use approval/rejection preview."""
    act_short = "approve" if action == "approve_leave" else "reject"
    if not request_id or not request_id.strip():
        return {"ok": False, "needs_clarification": True, "error": "Please provide the leave request ID (e.g. LV-27001)."}
    if act_short == "reject" and not (remarks or "").strip():
        return {
            "ok": False,
            "needs_clarification": True,
            "error": "A brief rejection reason is required per HR-11 §11.5 (e.g. 'Reject LV-27001 because team coverage is unavailable').",
        }

    async with get_session() as session:
        try:
            actor_row = await _get_active_actor(session, actor_id)
            req, owner, _ = await _load_request_and_owner(session, request_id, lock=False)
            stage = await _validate_decision_auth_and_stage(session, actor_row, req, owner, action=act_short)
        except LeaveError as exc:
            msg = str(exc)
            return {"ok": False, "unauthorized": "Unauthorized" in msg, "error": msg}

        bal_avail = None
        if req.leave_type in ("EL", "SL", "CL"):
            bal = (
                await session.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_id == req.employee_id,
                        LeaveBalance.leave_year == req.start_date.year,
                        LeaveBalance.leave_type == req.leave_type,
                    )
                )
            ).scalar_one_or_none()
            if bal:
                bal_avail = bal.available_days

        blocked_warning: Optional[str] = None
        if act_short == "approve" and req.requires_hr_approval:
            if stage == "pending_manager":
                blocked_warning = await _stage2_reviewer_check(session, req, "pending_dept_hr")
            elif stage in ("pending_dept_hr", "pending_hr"):
                blocked_warning = await _stage2_reviewer_check(session, req, "pending_hr_admin")

    payload = {
        "request_id": req.request_id,
        "expected_stage": stage,
        "remarks": (remarks or "").strip(),
    }
    if act_short == "approve":
        if stage.startswith("cancellation_pending"):
            effect = "Approves cancellation request, marks request cancelled, and restores deducted days."
        elif stage == "pending_manager" and req.requires_hr_approval:
            effect = "Completes Stage 1 (Manager). Request remains pending and advances to Stage 2 (Department HR); balance stays reserved."
        elif stage in ("pending_dept_hr", "pending_hr") and req.requires_hr_approval:
            effect = "Completes Stage 1 (Department HR). Request remains pending and advances to Stage 2 (HR Admin); balance stays reserved."
        else:
            effect = (
                "Completes final approval, sets status to approved, and deducts working days from remaining balance."
                if req.leave_type != "LWP"
                else "Completes final approval for LWP (no paid leave deduction)."
            )
    else:
        effect = (
            "Declines the cancellation request and keeps the leave approved."
            if stage.startswith("cancellation_pending")
            else "Sets status to rejected, stores rejection remarks, and releases reserved days without deducting remaining balance."
        )

    lines = [
        f"### Leave {'Approval' if act_short == 'approve' else 'Rejection'} Preview (Confirmation Required)",
        f"- **Request ID:** {req.request_id}",
        f"- **Applicant:** {owner.name} ({owner.employee_id} · {owner.department})",
        f"- **Leave Type & Dates:** {req.leave_type} | {req.start_date.isoformat()} to {req.end_date.isoformat()} ({req.working_days} working day(s))",
        f"- **Current Stage:** {stage}",
    ]
    if bal_avail is not None:
        lines.append(f"- **Applicant Current Available {req.leave_type} Balance:** {bal_avail} days")
    if payload["remarks"]:
        lines.append(f"- **Remarks / Reason:** {payload['remarks']}")
    lines.append(f"- **Action Impact:** {effect}")
    if blocked_warning:
        lines.append(f"- **Warning:** {blocked_warning}")
    lines.append("\nNo database change has been made yet. Reply **Confirm** to execute, or **Cancel** to abort.")
    preview_text = "\n".join(lines)

    conf = await create_pending_confirmation(
        user_id=actor_row.id,
        thread_id=thread_id,
        action_type=action,
        payload=payload,
        preview_text=preview_text,
    )
    return {
        "ok": True,
        "action_type": action,
        "confirmation_id": conf["confirmation_id"],
        "expires_at": conf["expires_at"],
        "preview": {
            **payload,
            "employee_id": owner.employee_id,
            "employee_name": owner.name,
            "working_days": req.working_days,
            "requires_hr_approval": bool(req.requires_hr_approval),
            "single_hr_warning": blocked_warning,
        },
        "single_hr_warning": blocked_warning,
        "preview_text": preview_text,
    }


async def approve_leave_tx(
    actor: User,
    *,
    request_id: str,
    remarks: str = "",
    expected_stage: Optional[str] = None,
    confirmation_id: Optional[str] = None,
    rest_confirmed: bool = False,
) -> Dict[str, Any]:
    """Approve an assigned leave stage (or future cancellation) atomically."""
    outbox: List[Tuple[str, str, str]] = []
    async with get_session() as session:
        actor_row = await _get_active_actor(session, actor.id)

        conf, err = await _lock_confirmation_precheck(
            session,
            confirmation_id=confirmation_id,
            rest_confirmed=rest_confirmed,
            actor_user_id=actor_row.id,
            action_type="approve_leave",
        )
        if err:
            return err

        req, owner, mgr = await _load_request_and_owner(session, request_id, lock=True)
        stage = await _validate_decision_auth_and_stage(session, actor_row, req, owner, action="approve")
        if expected_stage and expected_stage != stage:
            raise LeaveError(
                f"Request {req.request_id} is now in stage '{stage}', not '{expected_stage}'. Refresh and try again."
            )

        expected_payload = {
            "request_id": req.request_id,
            "expected_stage": stage,
            "remarks": (remarks or "").strip(),
        }
        hash_err = _verify_confirmation_hash(
            conf,
            actor_user_id=actor_row.id,
            action_type="approve_leave",
            expected_payload=expected_payload,
        )
        if hash_err:
            return hash_err

        now = _utc_now()
        bal_row: Optional[LeaveBalance] = None
        date_span = f"{req.start_date.isoformat()} to {req.end_date.isoformat()}"
        blocked_warning: Optional[str] = None
        clean_remarks = (remarks or "").strip()

        if stage.startswith("cancellation_pending"):
            req.status = "cancelled"
            req.approval_stage = "cancelled"
            if clean_remarks:
                if stage == "cancellation_pending_manager":
                    req.manager_remarks = clean_remarks
                elif stage == "cancellation_pending_dept_hr":
                    req.hr_remarks = clean_remarks
                else:
                    req.admin_remarks = clean_remarks
            if req.leave_type in ("EL", "SL", "CL"):
                bal_row = await _lock_paid_balance(session, req.employee_id, req.leave_type, req.start_date.year)
                bal_row.remaining_days = round(float(bal_row.remaining_days) + float(req.working_days), 2)
                if bal_row.used_days is not None:
                    bal_row.used_days = max(0.0, round(float(bal_row.used_days) - float(req.working_days), 2))
            await _add_leave_notification(
                session,
                outbox,
                owner,
                kind="leave_cancelled",
                title=f"Leave cancellation approved: {req.request_id}",
                body=(
                    f"Your cancellation for {req.leave_type} ({date_span}, {req.working_days} days) "
                    f"was approved by {actor_row.name}. Status: cancelled."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_cancel_approved:{req.request_id}",
            )

        elif stage == "pending_manager" and req.requires_hr_approval:
            # Employee extended leave Stage 1 -> Stage 2 (Department HR)
            req.manager_decision = "approved"
            req.manager_decided_by = actor_row.employee_id
            req.manager_decided_at = now
            if clean_remarks:
                req.manager_remarks = clean_remarks
            req.status = "pending"
            req.approval_stage = "pending_dept_hr"

            dept_hr = await _user_by_employee_id(session, getattr(req, "hr_approver_id", None))
            if not dept_hr:
                dept_hr = await _department_hr_for_dept(session, getattr(req, "department_id", None))
                if dept_hr:
                    req.hr_approver_id = dept_hr.employee_id
            blocked_warning = await _stage2_reviewer_check(session, req, "pending_dept_hr")

            await _add_leave_notification(
                session,
                outbox,
                owner,
                kind="leave_stage_updated",
                title=f"Leave request {req.request_id}: Manager approved",
                body=(
                    f"Manager {actor_row.name} approved Stage 1 for {req.leave_type} ({date_span}). "
                    + (
                        "Status: pending Department HR approval (currently blocked: Department HR unavailable)."
                        if blocked_warning
                        else "Status: pending Department HR approval."
                    )
                ),
                request_id=req.request_id,
                dedup_key=f"leave_mgr_approved:{req.request_id}",
            )
            if dept_hr and not blocked_warning:
                await _add_leave_notification(
                    session,
                    outbox,
                    dept_hr,
                    kind="leave_stage_dept_hr",
                    title=f"Department HR approval required: {req.request_id}",
                    body=(
                        f"{owner.name} ({owner.employee_id}) {req.leave_type} ({date_span}, {req.working_days} days) "
                        "passed manager review and awaits Department HR approval."
                    ),
                    request_id=req.request_id,
                    dedup_key=f"leave_stage_dept_hr:{req.request_id}:{dept_hr.employee_id}",
                )

        elif (
            stage in ("pending_dept_hr", "pending_hr")
            and req.requires_hr_approval
            and (getattr(req, "applicant_role", None) == "manager" or owner.role == "manager")
        ):
            # Manager extended leave Stage 1 (Dept HR) -> Stage 2 (HR Admin)
            req.hr_decision = "approved"
            req.hr_decided_by = actor_row.employee_id
            req.hr_decided_at = now
            if clean_remarks:
                req.hr_remarks = clean_remarks
            req.status = "pending"
            req.approval_stage = "pending_hr_admin"

            admin_u = await _user_by_employee_id(session, getattr(req, "admin_approver_id", None))
            if not admin_u or not admin_u.is_active:
                admin_u = await _active_hr_admin(session)
                if admin_u:
                    req.admin_approver_id = admin_u.employee_id
            blocked_warning = await _stage2_reviewer_check(session, req, "pending_hr_admin")

            await _add_leave_notification(
                session,
                outbox,
                owner,
                kind="leave_stage_updated",
                title=f"Leave request {req.request_id}: Department HR approved",
                body=(
                    f"Department HR {actor_row.name} approved Stage 1 for {req.leave_type} ({date_span}). "
                    "Status: pending HR Admin approval."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_dept_hr_approved:{req.request_id}",
            )
            if admin_u and not blocked_warning:
                await _add_leave_notification(
                    session,
                    outbox,
                    admin_u,
                    kind="leave_stage_hr_admin",
                    title=f"HR Admin approval required: {req.request_id}",
                    body=(
                        f"{owner.name} ({owner.employee_id}) {req.leave_type} ({date_span}, {req.working_days} days) "
                        "passed Department HR review and awaits HR Admin approval."
                    ),
                    request_id=req.request_id,
                    dedup_key=f"leave_stage_hr_admin:{req.request_id}:{admin_u.employee_id}",
                )

        else:
            # Final approval (Employee normal, Employee Stage 2, Manager normal, Manager Stage 2, or Dept HR)
            if stage == "pending_manager":
                req.manager_decision = "approved"
                req.manager_decided_by = actor_row.employee_id
                req.manager_decided_at = now
                if clean_remarks:
                    req.manager_remarks = clean_remarks
            elif stage in ("pending_dept_hr", "pending_hr"):
                req.hr_decision = "approved"
                req.hr_decided_by = actor_row.employee_id
                req.hr_decided_at = now
                if clean_remarks:
                    req.hr_remarks = clean_remarks
            else:
                req.admin_decision = "approved"
                req.admin_decided_by = actor_row.employee_id
                req.admin_decided_at = now
                if clean_remarks:
                    req.admin_remarks = clean_remarks

            if req.leave_type in ("EL", "SL", "CL"):
                bal_row = await _lock_paid_balance(session, req.employee_id, req.leave_type, req.start_date.year)
                days = float(req.working_days)
                if float(bal_row.remaining_days) < days:
                    raise LeaveError(
                        f"Cannot finalize approval: remaining {req.leave_type} balance ({bal_row.remaining_days}) "
                        f"is less than {days} working days."
                    )
                if float(bal_row.reserved_days) < days:
                    raise LeaveError(
                        f"Reservation inconsistency on {req.request_id}: reserved {bal_row.reserved_days} < {days}."
                    )
                bal_row.remaining_days = round(float(bal_row.remaining_days) - days, 2)
                bal_row.reserved_days = max(0.0, round(float(bal_row.reserved_days) - days, 2))
                if bal_row.used_days is not None:
                    bal_row.used_days = round(float(bal_row.used_days) + days, 2)
            elif req.leave_type == "CO":
                from db.comp_off_service import commit_comp_off_credits
                await commit_comp_off_credits(session, req.comp_off_allocations)

            req.status = "approved"
            req.approval_stage = "completed"

            await _add_leave_notification(
                session,
                outbox,
                owner,
                kind="leave_approved",
                title=f"Leave approved: {req.request_id}",
                body=(
                    f"Your {req.leave_type} request ({date_span}, {req.working_days} working day(s)) "
                    f"has been approved by {actor_row.name}. Status: approved."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_approved:{req.request_id}",
            )

        if bal_row is None and req.leave_type in ("EL", "SL", "CL"):
            bal_row = (
                await session.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_id == req.employee_id,
                        LeaveBalance.leave_year == req.start_date.year,
                        LeaveBalance.leave_type == req.leave_type,
                    )
                )
            ).scalar_one_or_none()

        await session.flush()
        await session.refresh(req)
        if bal_row is not None:
            await session.refresh(bal_row)

        result: Dict[str, Any] = {
            "approved": True,
            "finalized": req.status in ("approved", "cancelled"),
            "request": await _serialize_one(session, req, actor_row=actor_row),
            "balance": serialize_balance(bal_row) if bal_row else None,
        }
        if blocked_warning:
            result["single_hr_warning"] = blocked_warning
            result["blocked_reviewer_warning"] = blocked_warning
        if conf is not None:
            conf.status = "consumed"
            conf.consumed_at = now
            conf.result_json = result

    send_emails_in_background(outbox)
    return result


async def reject_leave_tx(
    actor: User,
    *,
    request_id: str,
    reason: str,
    expected_stage: Optional[str] = None,
    confirmation_id: Optional[str] = None,
    rest_confirmed: bool = False,
) -> Dict[str, Any]:
    """Reject an assigned leave request (with required reason) and release reservations once."""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise LeaveError("A rejection reason is required (HR-11 §11.5).")

    outbox: List[Tuple[str, str, str]] = []
    async with get_session() as session:
        actor_row = await _get_active_actor(session, actor.id)

        conf, err = await _lock_confirmation_precheck(
            session,
            confirmation_id=confirmation_id,
            rest_confirmed=rest_confirmed,
            actor_user_id=actor_row.id,
            action_type="reject_leave",
        )
        if err:
            return err

        req, owner, mgr = await _load_request_and_owner(session, request_id, lock=True)
        stage = await _validate_decision_auth_and_stage(session, actor_row, req, owner, action="reject")
        if expected_stage and expected_stage != stage:
            raise LeaveError(
                f"Request {req.request_id} is now in stage '{stage}', not '{expected_stage}'. Refresh and try again."
            )

        expected_payload = {
            "request_id": req.request_id,
            "expected_stage": stage,
            "remarks": clean_reason,
        }
        hash_err = _verify_confirmation_hash(
            conf,
            actor_user_id=actor_row.id,
            action_type="reject_leave",
            expected_payload=expected_payload,
        )
        if hash_err:
            return hash_err

        now = _utc_now()
        bal_row: Optional[LeaveBalance] = None
        date_span = f"{req.start_date.isoformat()} to {req.end_date.isoformat()}"

        if stage.startswith("cancellation_pending"):
            req.approval_stage = "completed"
            req.status = "approved"
            if stage == "cancellation_pending_manager":
                req.manager_remarks = clean_reason
            elif stage == "cancellation_pending_dept_hr":
                req.hr_remarks = clean_reason
            else:
                req.admin_remarks = clean_reason
            await _add_leave_notification(
                session,
                outbox,
                owner,
                kind="leave_cancel_rejected",
                title=f"Cancellation declined: {req.request_id}",
                body=(
                    f"Your cancellation request for {req.leave_type} ({date_span}) was declined by "
                    f"{actor_row.name}. Status remains approved."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_cancel_rejected:{req.request_id}",
            )
        else:
            if stage == "pending_manager":
                req.manager_decision = "rejected"
                req.manager_decided_by = actor_row.employee_id
                req.manager_decided_at = now
                req.manager_remarks = clean_reason
            elif stage in ("pending_dept_hr", "pending_hr"):
                req.hr_decision = "rejected"
                req.hr_decided_by = actor_row.employee_id
                req.hr_decided_at = now
                req.hr_remarks = clean_reason
            else:
                req.admin_decision = "rejected"
                req.admin_decided_by = actor_row.employee_id
                req.admin_decided_at = now
                req.admin_remarks = clean_reason

            req.status = "rejected"
            req.approval_stage = "rejected"

            if req.leave_type in ("EL", "SL", "CL"):
                bal_row = await _lock_paid_balance(session, req.employee_id, req.leave_type, req.start_date.year)
                days = float(req.working_days)
                if float(bal_row.reserved_days) < days:
                    raise LeaveError(
                        f"Reservation inconsistency on {req.request_id}: reserved {bal_row.reserved_days} < {days}."
                    )
                bal_row.reserved_days = max(0.0, round(float(bal_row.reserved_days) - days, 2))
            elif req.leave_type == "CO":
                from db.comp_off_service import release_comp_off_credits
                await release_comp_off_credits(session, req.comp_off_allocations)

            await _add_leave_notification(
                session,
                outbox,
                owner,
                kind="leave_rejected",
                title=f"Leave rejected: {req.request_id}",
                body=(
                    f"Your {req.leave_type} request ({date_span}, {req.working_days} working day(s)) "
                    f"was rejected by {actor_row.name}. Reason: {clean_reason}"
                ),
                request_id=req.request_id,
                dedup_key=f"leave_rejected:{req.request_id}",
            )

        await session.flush()
        await session.refresh(req)
        if bal_row is not None:
            await session.refresh(bal_row)

        result = {
            "rejected": True,
            "request": await _serialize_one(session, req, actor_row=actor_row),
            "balance": serialize_balance(bal_row) if bal_row else None,
        }
        if conf is not None:
            conf.status = "consumed"
            conf.consumed_at = now
            conf.result_json = result

    send_emails_in_background(outbox)
    return result


# --------------------------------------------------------------------------
# Withdrawal & Role-Specific Cancellation Workflow (HR-01 §1.10)
# --------------------------------------------------------------------------


def _validate_cancellation_policy(actor_row: User, req: LeaveRequest) -> str:
    """Return mode ('withdraw_pending' | 'request_future_cancel' | 'admin_direct_cancel') or raise LeaveError."""
    if req.employee_id != actor_row.employee_id:
        raise LeaveError(
            f"Unauthorized: you can only cancel your own leave requests ({req.request_id} belongs to {req.employee_id})."
        )
    if req.status == "cancelled":
        raise LeaveError(f"Leave request {req.request_id} is already cancelled.")
    if req.status == "rejected":
        raise LeaveError(f"Leave request {req.request_id} was rejected and cannot be cancelled.")

    if req.status == "pending":
        return "withdraw_pending"

    if req.status == "approved":
        ref_today = reference_today()
        if req.start_date <= ref_today:
            raise LeaveError(
                f"Leave request {req.request_id} ({req.start_date.isoformat()} to {req.end_date.isoformat()}) "
                "is already in the past or currently underway. Historical attendance corrections require HR review "
                "(HR-01 §1.10) and cannot be self-cancelled."
            )
        stage = req.approval_stage or ""
        if stage.startswith("cancellation_pending"):
            raise LeaveError(
                f"A cancellation request for {req.request_id} is already awaiting reviewer approval."
            )
        if actor_row.role == "hr_admin":
            return "admin_direct_cancel"
        return "request_future_cancel"

    raise LeaveError(f"Leave request {req.request_id} in status '{req.status}' cannot be cancelled.")


async def _cancellation_target_stage_and_reviewer(
    session: AsyncSession, owner: User, req: LeaveRequest
) -> Tuple[str, Optional[User]]:
    app_role = getattr(req, "applicant_role", None) or owner.role
    if app_role == "employee" or req.manager_id:
        rev = await _user_by_employee_id(session, req.manager_id or owner.manager_id)
        return "cancellation_pending_manager", rev
    if app_role == "manager":
        rev = await _user_by_employee_id(session, getattr(req, "hr_approver_id", None))
        if not rev:
            rev = await _department_hr_for_dept(session, getattr(req, "department_id", None) or owner.department_id)
        return "cancellation_pending_dept_hr", rev
    rev = await _user_by_employee_id(session, getattr(req, "admin_approver_id", None))
    if not rev:
        rev = await _active_hr_admin(session)
    return "cancellation_pending_hr_admin", rev


async def prepare_leave_cancellation(
    actor_id: str,
    *,
    request_id: Optional[str],
    reason: str = "",
    thread_id: Optional[str] = None,
) -> Dict[str, Any]:
    if not request_id or not request_id.strip():
        return {"ok": False, "needs_clarification": True, "error": "Please provide the leave request ID you want to cancel (e.g. LV-27001)."}

    async with get_session() as session:
        try:
            actor_row = await _get_active_actor(session, actor_id)
            req, owner, _ = await _load_request_and_owner(session, request_id, lock=False)
            mode = _validate_cancellation_policy(actor_row, req)
        except LeaveError as exc:
            msg = str(exc)
            return {"ok": False, "unauthorized": "Unauthorized" in msg, "error": msg}

        bal = None
        if req.leave_type in ("EL", "SL", "CL"):
            bal = (
                await session.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_id == req.employee_id,
                        LeaveBalance.leave_year == req.start_date.year,
                        LeaveBalance.leave_type == req.leave_type,
                    )
                )
            ).scalar_one_or_none()

        cancel_stage = None
        cancel_rev = None
        if mode == "request_future_cancel":
            cancel_stage, cancel_rev = await _cancellation_target_stage_and_reviewer(session, owner, req)

    payload = {
        "request_id": req.request_id,
        "expected_mode": mode,
        "reason": (reason or "").strip(),
    }
    if mode == "withdraw_pending":
        impact = (
            f"Withdraws pending request {req.request_id} immediately and releases "
            f"{req.working_days} reserved {req.leave_type} day(s)."
            if req.leave_type != "LWP"
            else f"Withdraws pending LWP request {req.request_id}."
        )
        proj = round(bal.available_days + float(req.working_days), 2) if bal else None
    elif mode == "admin_direct_cancel":
        impact = (
            f"Cancels HR Admin future recorded leave {req.request_id} directly (audited) and restores "
            f"{req.working_days} {req.leave_type} day(s)."
            if req.leave_type != "LWP"
            else f"Cancels HR Admin future recorded LWP {req.request_id} directly (audited)."
        )
        proj = round(bal.available_days + float(req.working_days), 2) if bal else None
    else:
        rev_label = (
            f"{cancel_rev.name} ({cancel_rev.employee_id})"
            if cancel_rev
            else f"designated reviewer ({cancel_stage})"
        )
        impact = (
            f"Submits a cancellation request for future approved leave {req.request_id}. "
            f"Approval from {rev_label} is required before {req.working_days} day(s) are restored."
        )
        proj = bal.available_days if bal else None

    lines = [
        "### Leave Cancellation Preview (Confirmation Required)",
        f"- **Request ID:** {req.request_id}",
        f"- **Current Status:** {req.status} ({req.approval_stage})",
        f"- **Leave Type & Dates:** {req.leave_type} | {req.start_date.isoformat()} to {req.end_date.isoformat()} ({req.working_days} working day(s))",
    ]
    if bal:
        lines.append(f"- **Current Available {req.leave_type} Balance:** {bal.available_days} days (Projected right after action: {proj} days)")
    lines.append(f"- **Policy Effect (HR-01 §1.10):** {impact}")
    if mode == "request_future_cancel" and (not cancel_rev or not cancel_rev.is_active):
        lines.append("- **Warning:** Designated cancellation reviewer is currently inactive or unavailable; request will wait until resolved.")
    lines.append("\nNo database change has been made yet. Reply **Confirm** to proceed, or **Cancel** to keep the request unchanged.")
    preview_text = "\n".join(lines)

    conf = await create_pending_confirmation(
        user_id=actor_row.id,
        thread_id=thread_id,
        action_type="cancel_leave",
        payload=payload,
        preview_text=preview_text,
    )
    return {
        "ok": True,
        "action_type": "cancel_leave",
        "confirmation_id": conf["confirmation_id"],
        "expires_at": conf["expires_at"],
        "preview": {**payload, "working_days": req.working_days, "leave_type": req.leave_type},
        "preview_text": preview_text,
    }


async def cancel_leave_tx(
    actor: User,
    *,
    request_id: str,
    reason: str = "",
    expected_mode: Optional[str] = None,
    confirmation_id: Optional[str] = None,
    rest_confirmed: bool = False,
) -> Dict[str, Any]:
    """Withdraw pending leave, direct-cancel HR Admin future leave (audited), or request role-scoped cancellation."""
    outbox: List[Tuple[str, str, str]] = []
    async with get_session() as session:
        actor_row = await _get_active_actor(session, actor.id)

        conf, err = await _lock_confirmation_precheck(
            session,
            confirmation_id=confirmation_id,
            rest_confirmed=rest_confirmed,
            actor_user_id=actor_row.id,
            action_type="cancel_leave",
        )
        if err:
            return err

        req, owner, mgr = await _load_request_and_owner(session, request_id, lock=True)
        mode = _validate_cancellation_policy(actor_row, req)
        if expected_mode and expected_mode != mode:
            raise LeaveError(
                f"Cancellation mode for {req.request_id} changed to '{mode}'. Please request a fresh preview."
            )

        expected_payload = {
            "request_id": req.request_id,
            "expected_mode": mode,
            "reason": (reason or "").strip(),
        }
        hash_err = _verify_confirmation_hash(
            conf,
            actor_user_id=actor_row.id,
            action_type="cancel_leave",
            expected_payload=expected_payload,
        )
        if hash_err:
            return hash_err

        now = _utc_now()
        bal_row: Optional[LeaveBalance] = None
        date_span = f"{req.start_date.isoformat()} to {req.end_date.isoformat()}"

        if mode == "withdraw_pending":
            prev_stage = req.approval_stage
            req.status = "cancelled"
            req.approval_stage = "cancelled"
            if req.leave_type in ("EL", "SL", "CL"):
                bal_row = await _lock_paid_balance(session, req.employee_id, req.leave_type, req.start_date.year)
                days = float(req.working_days)
                if float(bal_row.reserved_days) < days:
                    raise LeaveError(
                        f"Reservation inconsistency on {req.request_id}: reserved {bal_row.reserved_days} < {days}."
                    )
                bal_row.reserved_days = max(0.0, round(float(bal_row.reserved_days) - days, 2))
            elif req.leave_type == "CO":
                from db.comp_off_service import release_comp_off_credits
                await release_comp_off_credits(session, req.comp_off_allocations)

            recipients: List[User] = []
            if prev_stage == "pending_manager" and mgr:
                recipients.append(mgr)
            elif prev_stage in ("pending_dept_hr", "pending_hr"):
                if mgr and req.manager_decided_by:
                    recipients.append(mgr)
                hr_u = await _user_by_employee_id(session, getattr(req, "hr_approver_id", None))
                if not hr_u:
                    hr_u = await _department_hr_for_dept(session, getattr(req, "department_id", None))
                if hr_u:
                    recipients.append(hr_u)
            elif prev_stage == "pending_hr_admin":
                hr_u = await _user_by_employee_id(session, getattr(req, "hr_approver_id", None))
                if hr_u and req.hr_decided_by:
                    recipients.append(hr_u)
                adm_u = await _user_by_employee_id(session, getattr(req, "admin_approver_id", None))
                if not adm_u:
                    adm_u = await _active_hr_admin(session)
                if adm_u:
                    recipients.append(adm_u)

            for rec in recipients:
                await _add_leave_notification(
                    session,
                    outbox,
                    rec,
                    kind="leave_cancelled",
                    title=f"Leave request withdrawn: {req.request_id}",
                    body=(
                        f"{owner.name} ({owner.employee_id}) withdrew pending {req.leave_type} "
                        f"({date_span}, {req.working_days} days). Status: cancelled."
                    ),
                    request_id=req.request_id,
                    dedup_key=f"leave_withdrawn:{req.request_id}:{rec.employee_id}",
                )

        elif mode == "admin_direct_cancel":
            req.status = "cancelled"
            req.approval_stage = "cancelled"
            req.admin_remarks = (reason or "").strip() or "Direct audited cancellation by HR Admin"
            rem_before = None
            if req.leave_type in ("EL", "SL", "CL"):
                bal_row = await _lock_paid_balance(session, req.employee_id, req.leave_type, req.start_date.year)
                rem_before = float(bal_row.remaining_days)
                days = float(req.working_days)
                bal_row.remaining_days = round(float(bal_row.remaining_days) + days, 2)
                if bal_row.used_days is not None:
                    bal_row.used_days = max(0.0, round(float(bal_row.used_days) - days, 2))
            changes: Dict[str, Any] = {
                "request_id": {"before": req.request_id, "after": req.request_id},
                "status": {"before": "approved", "after": "cancelled"},
                "reason": {"before": None, "after": req.admin_remarks},
            }
            if bal_row is not None:
                changes["remaining_days"] = {
                    "before": rem_before,
                    "after": float(bal_row.remaining_days),
                }
            session.add(
                AuditLog(
                    actor_user_id=actor_row.id,
                    target_user_id=actor_row.id,
                    target_department_id=actor_row.department_id,
                    entity_type="leave_request",
                    entity_id=req.request_id,
                    action="admin_leave_cancelled",
                    changes=changes,
                )
            )

        else:
            # Future approved leave -> route cancellation to designated first-level approval authority
            target_stage, cancel_rev = await _cancellation_target_stage_and_reviewer(session, owner, req)
            req.approval_stage = target_stage
            if target_stage == "cancellation_pending_dept_hr" and cancel_rev:
                req.hr_approver_id = cancel_rev.employee_id
            elif target_stage == "cancellation_pending_hr_admin" and cancel_rev:
                req.admin_approver_id = cancel_rev.employee_id

            if cancel_rev and cancel_rev.is_active and cancel_rev.employment_status != "inactive":
                await _add_leave_notification(
                    session,
                    outbox,
                    cancel_rev,
                    kind="leave_cancel_requested",
                    title=f"Leave cancellation requested: {req.request_id}",
                    body=(
                        f"{owner.name} ({owner.employee_id}) requested cancellation of future approved "
                        f"{req.leave_type} ({date_span}, {req.working_days} days). Reviewer approval required before balance restoration."
                    ),
                    request_id=req.request_id,
                    dedup_key=f"leave_cancel_requested:{req.request_id}:{cancel_rev.employee_id}",
                )

        if bal_row is None and req.leave_type in ("EL", "SL", "CL"):
            bal_row = (
                await session.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_id == req.employee_id,
                        LeaveBalance.leave_year == req.start_date.year,
                        LeaveBalance.leave_type == req.leave_type,
                    )
                )
            ).scalar_one_or_none()

        await session.flush()
        await session.refresh(req)
        if bal_row is not None:
            await session.refresh(bal_row)

        result = {
            "cancelled": req.status == "cancelled",
            "cancellation_requested": mode == "request_future_cancel",
            "mode": mode,
            "request": await _serialize_one(session, req, actor_row=actor_row),
            "balance": serialize_balance(bal_row) if bal_row else None,
        }
        if conf is not None:
            conf.status = "consumed"
            conf.consumed_at = now
            conf.result_json = result

    send_emails_in_background(outbox)
    return result
