"""
Transactional leave workflow services, single-use confirmations, and notifications (Phase 6).

All four leave mutations — apply_leave, approve_leave, reject_leave, cancel_leave —
share this single backend service layer, enforcing:
  - Server-side RBAC (never trusting LLM-supplied IDs or `confirmed` flags)
  - Deterministic policy & balance validation (reusing core/leave_policy.py)
  - PostgreSQL row-level locks (SELECT ... FOR UPDATE) for concurrency safety
  - Single-use, expiry-bounded PendingActionConfirmation consumption in the same TX
  - Deduplicated in-app notifications via existing Notification infrastructure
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
    is_valid_half_day_increment,
    required_notice_and_approval,
    working_days_notice_between,
)
from core.notifier import send_emails_in_background
from core.timeutil import extract_date_range_from_text, parse_date, reference_today
from db.leave_repository import (
    LeaveError,
    normalize_leave_type,
    serialize_balance,
    serialize_leave_request,
)
from db.models import (
    LeaveBalance,
    LeaveRequest,
    Notification,
    PendingActionConfirmation,
    User,
)
from db.session import get_session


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
# Notification & Sequence Helpers
# --------------------------------------------------------------------------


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
    if not recipient or not recipient.is_active:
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
# Shared Eligibility & Preview Builders (No DB Mutations)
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
    """Validate leave application rules cleanly; shared by preview and transactional commit."""
    if actor_row.employment_status == "pending_onboarding" or not actor_row.joining_date:
        raise LeaveError("Your HR onboarding is pending. Contact HR to configure your profile before applying.")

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

    notice_info = required_notice_and_approval(norm_lt, effective_days)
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

    # Check overlapping pending/approved requests (HR-11 §11.8)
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

    # Balance validation for paid leave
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

    requires_hr = (
        norm_lt == "LWP"
        or (norm_lt == "EL" and effective_days > 5.0)
        or (actor_row.manager_id is None)
    )
    approver_levels: List[str] = []
    if actor_row.manager_id:
        approver_levels.append("manager")
    if requires_hr:
        approver_levels.append("hr")

    mgr_user = None
    if actor_row.manager_id:
        mgr_user = (
            await session.execute(select(User).where(User.employee_id == actor_row.manager_id))
        ).scalar_one_or_none()

    return {
        "leave_type": norm_lt,
        "start_date": start_date_val,
        "end_date": end_d,
        "working_days": effective_days,
        "working_days_breakdown": calc,
        "requires_hr_approval": requires_hr,
        "initial_stage": "pending_manager" if actor_row.manager_id else "pending_hr",
        "approver_levels": approver_levels,
        "manager": mgr_user,
        "balance_row": bal_row,
        "remaining_before": rem_before,
        "reserved_before": res_before,
        "available_before": avail_before,
        "projected_available": projected_avail,
        "medical_certificate_required": bool(norm_lt == "SL" and effective_days >= 3.0),
    }


def _format_apply_preview(
    actor_row: User, validated: Dict[str, Any], reason: str
) -> str:
    lt = validated["leave_type"]
    s_d = validated["start_date"].isoformat()
    e_d = validated["end_date"].isoformat()
    wd = validated["working_days"]
    levels = " + ".join(lv.upper() if lv == "hr" else "Reporting Manager" for lv in validated["approver_levels"])
    mgr = validated.get("manager")
    mgr_str = f" ({mgr.name}, {mgr.employee_id})" if mgr else ""

    lines = [
        "### Leave Application Preview (Confirmation Required)",
        f"- **Employee:** {actor_row.name} ({actor_row.employee_id})",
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
    lines.append(f"- **Required Approval Levels:** {levels}{mgr_str}")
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
        actor_row = await session.get(User, actor_id)
        if not actor_row or not actor_row.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}

        if target_employee and target_employee.strip():
            low = target_employee.strip().lower().lstrip("@")
            if low not in ("me", "myself", "self", "i", "my", actor_row.employee_id.lower(), actor_row.name.lower()):
                return {
                    "ok": False,
                    "unauthorized": True,
                    "error": "Unauthorized: employees cannot submit leave applications on behalf of another employee.",
                }

        # Extract dates deterministically when raw_question is given
        parsed_s: Optional[date] = None
        parsed_e: Optional[date] = None
        nl = extract_date_range_from_text(raw_question) if raw_question else None
        if nl and nl.get("ambiguous"):
            return {
                "ok": False,
                "needs_clarification": True,
                "error": nl.get("clarification") or "Please clarify the exact leave dates.",
            }
        try:
            parsed_s = parse_date(start_date)
            parsed_e = parse_date(end_date)
        except ValueError as exc:
            return {"ok": False, "needs_clarification": True, "error": str(exc)}

        if nl and nl.get("start_date"):
            parsed_s = nl["start_date"]
            parsed_e = nl["end_date"] or parsed_s
        if parsed_s and not parsed_e:
            parsed_e = parsed_s

        # Do not let LLM calendar-day guesses override deterministic working-day calculation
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
                "ok": False,
                "needs_clarification": True,
                "error": f"Please specify the {' and '.join(missing)} before submitting your leave application.",
            }

        try:
            validated = await _validate_application_in_session(
                session,
                actor_row,
                leave_type=leave_type,
                start_date_val=parsed_s,
                end_date_val=parsed_e,
                requested_days=effective_requested_days,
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
    """Execute leave submission atomically: revalidate, lock, reserve balance, insert request, notify."""
    outbox: List[Tuple[str, str, str]] = []

    async with get_session() as session:
        actor_row = (
            await session.execute(select(User).where(User.id == actor.id).with_for_update())
        ).scalar_one_or_none()
        if not actor_row or not actor_row.is_active:
            raise LeaveError("Authenticated user not found or inactive.")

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

        # Reserve balance for paid leave
        bal_row: Optional[LeaveBalance] = validated["balance_row"]
        if bal_row is not None:
            bal_row.reserved_days = round(float(bal_row.reserved_days) + validated["working_days"], 2)
            if bal_row.reserved_days > bal_row.remaining_days:
                raise LeaveError("Insufficient remaining leave balance for reservation.")

        req_id = await _next_leave_request_id(session, validated["start_date"])
        req = LeaveRequest(
            request_id=req_id,
            employee_id=actor_row.employee_id,
            manager_id=actor_row.manager_id,
            leave_type=validated["leave_type"],
            start_date=validated["start_date"],
            end_date=validated["end_date"],
            working_days=validated["working_days"],
            reason=(reason or "").strip(),
            status="pending",
            requires_hr_approval=validated["requires_hr_approval"],
            approval_stage=validated["initial_stage"],
            submitted_date=reference_today(),
        )
        session.add(req)
        await session.flush()

        # Notify assigned approver(s) atomically
        date_span = f"{req.start_date.isoformat()} to {req.end_date.isoformat()}"
        if validated["initial_stage"] == "pending_manager" and validated.get("manager"):
            mgr = validated["manager"]
            await _add_leave_notification(
                session,
                outbox,
                mgr,
                kind="leave_submitted",
                title=f"Leave approval needed: {req.request_id}",
                body=(
                    f"{actor_row.name} ({actor_row.employee_id}) submitted {req.leave_type} "
                    f"for {req.working_days} working day(s) ({date_span}). Status: pending manager approval."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_submitted:{req.request_id}:{mgr.employee_id}",
            )
        else:
            hr_users = (
                await session.execute(select(User).where(User.role == "hr", User.is_active.is_(True)))
            ).scalars().all()
            for hru in hr_users:
                await _add_leave_notification(
                    session,
                    outbox,
                    hru,
                    kind="leave_submitted",
                    title=f"HR leave approval needed: {req.request_id}",
                    body=(
                        f"{actor_row.name} ({actor_row.employee_id}) submitted {req.leave_type} "
                        f"({date_span}, {req.working_days} days). Status: pending HR approval."
                    ),
                    request_id=req.request_id,
                    dedup_key=f"leave_submitted:{req.request_id}:{hru.employee_id}",
                )

        await session.flush()
        await session.refresh(req)
        if bal_row is not None:
            await session.refresh(bal_row)

        result = {
            "submitted": True,
            "request": serialize_leave_request(
                req,
                employee_name=actor_row.name,
                manager_name=validated["manager"].name if validated.get("manager") else None,
            ),
            "balance": serialize_balance(bal_row) if bal_row else None,
            "required_approvers": validated["approver_levels"],
        }
        if conf is not None:
            conf.status = "consumed"
            conf.consumed_at = _utc_now()
            conf.result_json = result

    send_emails_in_background(outbox)
    return result


# --------------------------------------------------------------------------
# Shared Approver / Owner Lookup & Authorization Helpers
# --------------------------------------------------------------------------


async def _load_request_and_owner(
    session: AsyncSession, request_id: str, *, lock: bool = False
) -> Tuple[LeaveRequest, User, Optional[User]]:
    rid = (request_id or "").strip().upper()
    if not rid:
        raise LeaveError("Leave request ID (e.g. LV-27001) is required.")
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
        raise LeaveError(f"Employee '{req.employee_id}' for request {rid} not found.")
    mgr = None
    if req.manager_id:
        mgr = (
            await session.execute(select(User).where(User.employee_id == req.manager_id))
        ).scalar_one_or_none()
    return req, owner, mgr


def _is_assigned_manager(actor_row: User, req: LeaveRequest, owner: User) -> bool:
    if actor_row.role != "manager":
        return False
    return actor_row.employee_id == req.manager_id or actor_row.employee_id == owner.manager_id


def _validate_decision_auth_and_stage(
    actor_row: User, req: LeaveRequest, owner: User, *, action: str
) -> str:
    """Return applicable stage ('pending_manager' | 'pending_hr' | 'cancellation_pending_manager')."""
    if req.employee_id == actor_row.employee_id:
        raise LeaveError(
            f"Unauthorized: employees cannot {action} their own leave request ({req.request_id}, HR-11 §11.8)."
        )

    if req.status == "approved" and req.approval_stage == "cancellation_pending_manager":
        if _is_assigned_manager(actor_row, req, owner) or actor_row.role == "hr":
            return "cancellation_pending_manager"
        raise LeaveError(
            f"Unauthorized: you are not authorized to review the cancellation of {req.request_id}."
        )

    if req.status == "approved":
        raise LeaveError(f"Leave request {req.request_id} has already been approved.")
    if req.status == "rejected":
        raise LeaveError(f"Leave request {req.request_id} has already been rejected.")
    if req.status == "cancelled":
        raise LeaveError(f"Leave request {req.request_id} has already been cancelled.")
    if req.status != "pending":
        raise LeaveError(f"Leave request {req.request_id} is in status '{req.status}'.")

    stage = req.approval_stage or "pending_manager"
    if stage == "pending_manager":
        if _is_assigned_manager(actor_row, req, owner):
            return "pending_manager"
        if actor_row.role == "hr" and req.manager_id:
            raise LeaveError(
                f"Leave request {req.request_id} requires reporting manager approval first before HR review."
            )
        if actor_row.role == "hr" and not req.manager_id:
            return "pending_hr"
        raise LeaveError(
            f"Unauthorized: only the assigned reporting manager may {action} leave request {req.request_id}."
        )

    if stage == "pending_hr":
        if actor_row.role != "hr":
            raise LeaveError(
                f"Leave request {req.request_id} has already cleared manager review and awaits HR approval (role: hr)."
            )
        if action == "approve" and req.manager_decided_by == actor_row.employee_id and req.manager_id is not None:
            raise LeaveError(
                "A single approver cannot satisfy both manager and HR stages on the same request."
            )
        return "pending_hr"

    raise LeaveError(f"Unsupported approval stage '{stage}' on {req.request_id}.")


async def prepare_leave_decision(
    actor_id: str,
    *,
    action: str,  # "approve_leave" | "reject_leave"
    request_id: Optional[str],
    remarks: str = "",
    thread_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate authorization & state and store a single-use approval/rejection preview."""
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
        actor_row = await session.get(User, actor_id)
        if not actor_row or not actor_row.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        try:
            req, owner, _ = await _load_request_and_owner(session, request_id, lock=False)
            stage = _validate_decision_auth_and_stage(actor_row, req, owner, action=act_short)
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

    payload = {
        "request_id": req.request_id,
        "expected_stage": stage,
        "remarks": (remarks or "").strip(),
    }
    if act_short == "approve":
        if stage == "cancellation_pending_manager":
            effect = "Approves employee cancellation request, marks request cancelled, and restores deducted days."
        elif stage == "pending_manager" and req.requires_hr_approval:
            effect = "Completes Stage 1 (Manager). Request remains pending and advances to Stage 2 (HR); balance stays reserved."
        else:
            effect = (
                "Completes final approval, sets status to approved, and deducts working days from remaining balance."
                if req.leave_type != "LWP"
                else "Completes final approval for LWP (no paid leave deduction)."
            )
    else:
        effect = (
            "Declines the cancellation request and keeps the leave approved."
            if stage == "cancellation_pending_manager"
            else "Sets status to rejected, stores rejection remarks, and releases reserved days without deducting remaining balance."
        )

    lines = [
        f"### Leave {'Approval' if act_short == 'approve' else 'Rejection'} Preview (Confirmation Required)",
        f"- **Request ID:** {req.request_id}",
        f"- **Employee:** {owner.name} ({owner.employee_id})",
        f"- **Leave Type & Dates:** {req.leave_type} | {req.start_date.isoformat()} to {req.end_date.isoformat()} ({req.working_days} working day(s))",
        f"- **Current Stage:** {stage}",
    ]
    if bal_avail is not None:
        lines.append(f"- **Employee Current Available {req.leave_type} Balance:** {bal_avail} days")
    if payload["remarks"]:
        lines.append(f"- **Remarks / Reason:** {payload['remarks']}")
    lines.append(f"- **Action Impact:** {effect}")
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
        "preview": {**payload, "employee_id": owner.employee_id, "employee_name": owner.name, "working_days": req.working_days},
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
    """Approve a pending leave stage (or pending future cancellation) transactionally."""
    outbox: List[Tuple[str, str, str]] = []

    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        if not actor_row or not actor_row.is_active:
            raise LeaveError("Authenticated user not found or inactive.")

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
        stage = _validate_decision_auth_and_stage(actor_row, req, owner, action="approve")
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

        if stage == "cancellation_pending_manager":
            req.status = "cancelled"
            req.approval_stage = "cancelled"
            if (remarks or "").strip():
                req.manager_remarks = (remarks or "").strip()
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
            req.manager_decision = "approved"
            req.manager_decided_by = actor_row.employee_id
            req.manager_decided_at = now
            if (remarks or "").strip():
                req.manager_remarks = (remarks or "").strip()
            req.status = "pending"
            req.approval_stage = "pending_hr"

            await _add_leave_notification(
                session,
                outbox,
                owner,
                kind="leave_stage_updated",
                title=f"Leave request {req.request_id}: Manager approved",
                body=(
                    f"Manager {actor_row.name} approved Stage 1 for {req.leave_type} ({date_span}). "
                    "Status: pending HR approval."
                ),
                request_id=req.request_id,
                dedup_key=f"leave_mgr_approved:{req.request_id}",
            )
            hr_users = (
                await session.execute(select(User).where(User.role == "hr", User.is_active.is_(True)))
            ).scalars().all()
            for hru in hr_users:
                await _add_leave_notification(
                    session,
                    outbox,
                    hru,
                    kind="leave_stage_hr",
                    title=f"HR approval required: {req.request_id}",
                    body=(
                        f"{owner.name} ({owner.employee_id}) {req.leave_type} ({date_span}, {req.working_days} days) "
                        "passed manager review and awaits HR approval."
                    ),
                    request_id=req.request_id,
                    dedup_key=f"leave_stage_hr:{req.request_id}:{hru.employee_id}",
                )
        else:
            # Final approval (either pending_manager without HR, or pending_hr)
            if stage == "pending_manager":
                req.manager_decision = "approved"
                req.manager_decided_by = actor_row.employee_id
                req.manager_decided_at = now
                if (remarks or "").strip():
                    req.manager_remarks = (remarks or "").strip()
            else:
                req.hr_decision = "approved"
                req.hr_decided_by = actor_row.employee_id
                req.hr_decided_at = now
                if (remarks or "").strip():
                    req.hr_remarks = (remarks or "").strip()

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

        result = {
            "approved": True,
            "finalized": req.status in ("approved", "cancelled"),
            "request": serialize_leave_request(
                req, employee_name=owner.name, manager_name=mgr.name if mgr else None
            ),
            "balance": serialize_balance(bal_row) if bal_row else None,
        }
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
    """Reject a pending leave request transactionally and release reserved balance."""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise LeaveError("A rejection reason is required (HR-11 §11.5).")

    outbox: List[Tuple[str, str, str]] = []
    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        if not actor_row or not actor_row.is_active:
            raise LeaveError("Authenticated user not found or inactive.")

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
        stage = _validate_decision_auth_and_stage(actor_row, req, owner, action="reject")
        if expected_stage and expected_stage != stage:
            raise LeaveError(
                f"Request {req.request_id} is now in stage '{stage}', not '{expected_stage}'."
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

        if stage == "cancellation_pending_manager":
            req.approval_stage = "completed"
            req.manager_remarks = clean_reason
            req.status = "approved"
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
            else:
                req.hr_decision = "rejected"
                req.hr_decided_by = actor_row.employee_id
                req.hr_decided_at = now
                req.hr_remarks = clean_reason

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
            "request": serialize_leave_request(
                req, employee_name=owner.name, manager_name=mgr.name if mgr else None
            ),
            "balance": serialize_balance(bal_row) if bal_row else None,
        }
        if conf is not None:
            conf.status = "consumed"
            conf.consumed_at = now
            conf.result_json = result

    send_emails_in_background(outbox)
    return result


# --------------------------------------------------------------------------
# Cancellation Workflow (HR-01 §1.10)
# --------------------------------------------------------------------------


def _validate_cancellation_policy(actor_row: User, req: LeaveRequest) -> str:
    """Return cancellation mode ('withdraw_pending' | 'request_future_cancel') or raise LeaveError."""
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
        if req.approval_stage == "cancellation_pending_manager":
            raise LeaveError(
                f"A cancellation request for {req.request_id} is already awaiting manager approval."
            )
        return "request_future_cancel"

    raise LeaveError(f"Leave request {req.request_id} in status '{req.status}' cannot be cancelled.")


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
        actor_row = await session.get(User, actor_id)
        if not actor_row or not actor_row.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        try:
            req, _, mgr = await _load_request_and_owner(session, request_id, lock=False)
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
    else:
        mgr_label = f"{mgr.name} ({mgr.employee_id})" if mgr else "your reporting manager"
        impact = (
            f"Submits a cancellation request for future approved leave {req.request_id}. "
            f"Per HR-01 §1.10, manager approval from {mgr_label} is required before {req.working_days} day(s) are restored."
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
    """Cancel/withdraw pending leave or initiate manager-gated cancellation for future approved leave."""
    outbox: List[Tuple[str, str, str]] = []
    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        if not actor_row or not actor_row.is_active:
            raise LeaveError("Authenticated user not found or inactive.")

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

            if mgr:
                await _add_leave_notification(
                    session,
                    outbox,
                    mgr,
                    kind="leave_cancelled",
                    title=f"Leave request withdrawn: {req.request_id}",
                    body=(
                        f"{owner.name} ({owner.employee_id}) withdrew pending {req.leave_type} "
                        f"({date_span}, {req.working_days} days). Status: cancelled."
                    ),
                    request_id=req.request_id,
                    dedup_key=f"leave_withdrawn:{req.request_id}:{mgr.employee_id}",
                )
            if prev_stage == "pending_hr":
                hr_users = (
                    await session.execute(select(User).where(User.role == "hr", User.is_active.is_(True)))
                ).scalars().all()
                for hru in hr_users:
                    await _add_leave_notification(
                        session,
                        outbox,
                        hru,
                        kind="leave_cancelled",
                        title=f"Leave request withdrawn: {req.request_id}",
                        body=(
                            f"{owner.name} ({owner.employee_id}) withdrew {req.leave_type} "
                            f"({date_span}). Status: cancelled."
                        ),
                        request_id=req.request_id,
                        dedup_key=f"leave_withdrawn:{req.request_id}:{hru.employee_id}",
                    )
        else:
            # Future approved leave -> awaiting manager approval before balance restoration (HR-01 §1.10)
            req.approval_stage = "cancellation_pending_manager"
            if mgr:
                await _add_leave_notification(
                    session,
                    outbox,
                    mgr,
                    kind="leave_cancel_requested",
                    title=f"Leave cancellation requested: {req.request_id}",
                    body=(
                        f"{owner.name} ({owner.employee_id}) requested cancellation of future approved "
                        f"{req.leave_type} ({date_span}, {req.working_days} days). Manager approval required before balance restoration."
                    ),
                    request_id=req.request_id,
                    dedup_key=f"leave_cancel_requested:{req.request_id}:{mgr.employee_id}",
                )
            else:
                hr_users = (
                    await session.execute(select(User).where(User.role == "hr", User.is_active.is_(True)))
                ).scalars().all()
                for hru in hr_users:
                    await _add_leave_notification(
                        session,
                        outbox,
                        hru,
                        kind="leave_cancel_requested",
                        title=f"Leave cancellation requested: {req.request_id}",
                        body=(
                            f"{owner.name} ({owner.employee_id}) requested cancellation of future approved "
                            f"{req.leave_type} ({date_span}). HR approval required."
                        ),
                        request_id=req.request_id,
                        dedup_key=f"leave_cancel_requested:{req.request_id}:{hru.employee_id}",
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
            "request": serialize_leave_request(
                req, employee_name=owner.name, manager_name=mgr.name if mgr else None
            ),
            "balance": serialize_balance(bal_row) if bal_row else None,
        }
        if conf is not None:
            conf.status = "consumed"
            conf.consumed_at = now
            conf.result_json = result

    send_emails_in_background(outbox)
    return result
