"""Consolidated multi-category request & approval-history retrieval (0 new MCP tools / tables).

Reuses the 5 existing PostgreSQL tables directly with strict 4-role RBAC:
  - LeaveRequest
  - WfhRequest
  - CompOffClaim
  - LearningApprovalRequest
  - ReimbursementClaim

Key guarantees:
  - `decided_by_me` inspects ACTUAL reviewer actor IDs (`manager_decided_by`, `hr_decided_by`,
    `admin_decided_by`, `decided_by`) and timestamps — NOT `status == "approved"`.
  - Includes multi-stage Stage-1 decisions even if Stage 2 is still pending.
  - Excludes HR Admin direct personal recordings (`admin_decision == "recorded"` or self-records).
  - Isolates per-category errors so a failed query is reported explicitly, never hidden as 0.
  - Never exposes private receipt contents or file paths.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select

from app.config import settings
from core.timeutil import today_local

from db.models import (
    CompOffClaim,
    Department,
    LearningApprovalRequest,
    LeaveRequest,
    ReimbursementClaim,
    User,
    WfhRequest,
)
from db.reimbursement_service import paise_to_inr
from db.session import get_session


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_dt(dt: Optional[datetime]) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "—"


async def _dept_hr_dept_ids(session, user: User) -> List[str]:
    rows = (
        await session.execute(
            select(Department.id).where(Department.hr_user_id == user.id, Department.is_active.is_(True))
        )
    ).scalars().all()
    return list(rows)


async def _users_by_eids(session, eids: set) -> Dict[str, str]:
    clean = {e for e in eids if e}
    if not clean:
        return {}
    rows = (await session.execute(select(User.employee_id, User.name).where(User.employee_id.in_(clean)))).all()
    return {r[0]: r[1] for r in rows}


def match_consolidated_intent(question: str, role: str) -> Optional[Dict[str, Any]]:
    """Deterministically detect general consolidated-request & approval-history queries.

    Returns None if the query mentions a specific single category (so normal single-tool
    routing runs unchanged) or does not match a consolidated request pattern.
    """
    q = (question or "").strip()
    low = q.lower()

    # Do NOT intercept single-category requests (let normal routing handle them specifically)
    single_cat_words = (
        "leave request", "leave balance", "earned leave", "sick leave", "casual leave", "lwp",
        "wfh request", "work from home request", "remote work request",
        "comp-off claim", "comp off claim", "comp-off balance", "comp off balance",
        "course request", "course approval", "learning request", "learning allowance",
        "reimbursement claim", "reimbursement balance", "task ", "tasks",
    )
    # Allow explicit "only X" follow-ups to pass through handled below only if flagged
    if any(w in low for w in single_cat_words):
        return None

    # Exclude policy / write / apply / approve action phrases
    if any(w in low for w in ("policy", "apply ", "submit ", "cancel ", "withdraw ", "approve ", "reject ", "rule", "how to", "can i ", "am i ", "eligible")):
        if not any(p in low for p in ("did i approve", "did i reject", "i have approved", "i have rejected", "i approved", "i rejected", "awaiting my approval", "waiting for my approval")):
            return None

    days_window: Optional[int] = 7 if ("this week" in low or "recent" in low) else (30 if "this month" in low else None)

    # 1. Decisions made BY ME (approval / rejection history)
    if re.search(r"\b(approvals?\s+from\s+my\s+side|did\s+i\s+approve|i\s+(?:have\s+)?approved|requests?\s+i\s+approved|employees['’]?\s+requests?\s+did\s+i\s+approve|recent\s+approvals?|my\s+approval\s+history)\b", low):
        if "my applications" in low or "my recently approved" in low:
            return {"mode": "my_approved_apps", "decision": "approved", "days": days_window}
        return {"mode": "decided_by_me", "decision": "approved", "days": days_window, "count_only": low.startswith("how many")}
    if re.search(r"\b(did\s+i\s+reject|i\s+(?:have\s+)?rejected|requests?\s+i\s+rejected|rejections?\s+from\s+my\s+side|recent\s+rejections?)\b", low):
        return {"mode": "decided_by_me", "decision": "rejected", "days": days_window, "count_only": low.startswith("how many")}

    # 2. My own approved / rejected applications
    if re.search(r"\b(my\s+(?:recently\s+)?approved\s+(?:applications?|requests?))\b", low):
        return {"mode": "my_approved_apps", "decision": "approved", "days": days_window}
    if re.search(r"\b(my\s+(?:recently\s+)?rejected\s+(?:applications?|requests?))\b", low):
        return {"mode": "my_rejected_apps", "decision": "rejected", "days": days_window}

    # 3. Requests awaiting MY approval
    if re.search(r"\b((?:a?waiting)\s+(?:for\s+)?my\s+approval|pending\s+approvals?|needs?\s+my\s+approval|to\s+approve|pending\s+on\s+me)\b", low):
        return {"mode": "awaiting_my_approval", "count_only": low.startswith("how many")}

    # 4. Team / Department pending requests
    if re.search(r"\b(my\s+team['’]?s?\s+pending|pending\s+requests?\s+in\s+my\s+(?:assigned\s+)?department)\b", low):
        return {"mode": "team_pending"}

    # 5. General pending requests (all categories!)
    if re.search(r"\b(all\s+)?(?:my\s+)?pending\s+requests?\b", low):
        if "my pending" in low or role == "employee":
            return {"mode": "my_pending"}
        return {"mode": "pending_combined"}

    # 6. All my submitted requests / applications
    if re.search(r"\b(all\s+)?my\s+(?:submitted\s+)?(?:requests?|applications?)\b", low):
        return {"mode": "my_submitted"}

    return None


def resolve_date_window(date_range: Optional[str]) -> Tuple[Optional[datetime], Optional[datetime], Optional[str]]:
    """Resolve calendar date windows in the app's configured timezone (IST by default).

    Never includes future timestamps beyond end of today for historical decision queries.
    """
    if not date_range or not str(date_range).strip():
        return None, None, None
    key = str(date_range).strip().lower().replace(" ", "_").replace("-", "_")
    tz = ZoneInfo(settings.app_timezone or "Asia/Kolkata")
    today: date = today_local()

    def _bounds(s_d: date, e_d: date) -> Tuple[datetime, datetime]:
        if e_d > today:
            e_d = today
        s_dt = datetime.combine(s_d, time.min, tzinfo=tz).astimezone(timezone.utc)
        e_dt = datetime.combine(e_d, time.max, tzinfo=tz).astimezone(timezone.utc)
        return s_dt, e_dt

    if key == "today":
        s, e = _bounds(today, today)
        return s, e, f"{today.isoformat()} (today)"
    if key == "yesterday":
        y = today - timedelta(days=1)
        s, e = _bounds(y, y)
        return s, e, f"{y.isoformat()} (yesterday)"
    if key == "this_week":
        mon = today - timedelta(days=today.weekday())
        s, e = _bounds(mon, today)
        return s, e, f"{mon.isoformat()} to {today.isoformat()} (this week)"
    if key == "last_week":
        this_mon = today - timedelta(days=today.weekday())
        mon = this_mon - timedelta(days=7)
        sun = this_mon - timedelta(days=1)
        s, e = _bounds(mon, sun)
        return s, e, f"{mon.isoformat()} to {sun.isoformat()} (last week)"
    if key == "this_month":
        first = today.replace(day=1)
        s, e = _bounds(first, today)
        return s, e, f"{first.isoformat()} to {today.isoformat()} (this month)"
    if key == "last_month":
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        s, e = _bounds(first_prev, last_prev)
        return s, e, f"{first_prev.isoformat()} to {last_prev.isoformat()} (last month)"
    if key in ("last_7_days", "recent", "recently"):
        start = today - timedelta(days=6)
        s, e = _bounds(start, today)
        return s, e, f"{start.isoformat()} to {today.isoformat()} (last 7 days)"
    if key == "last_30_days":
        start = today - timedelta(days=29)
        s, e = _bounds(start, today)
        return s, e, f"{start.isoformat()} to {today.isoformat()} (last 30 days)"
    if key == "this_year":
        jan1 = date(today.year, 1, 1)
        s, e = _bounds(jan1, today)
        return s, e, f"{jan1.isoformat()} to {today.isoformat()} (this year)"
    return None, None, None


async def fetch_consolidated_requests(
    actor_id: str,
    *,
    mode: str,
    decision: Optional[str] = None,
    days: Optional[int] = None,
    date_range: Optional[str] = None,
    only_category: Optional[str] = None,
    categories: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Fetch consolidated records across Leave, WFH, Comp-off, Learning & Reimbursement."""
    if date_range:
        win_start, win_end, win_label = resolve_date_window(date_range)
    elif days:
        win_start = _utc_now() - timedelta(days=days)
        win_end = _utc_now()
        win_label = f"last {days} days"
    else:
        win_start, win_end, win_label = None, None, None

    cat_set = None
    if only_category:
        cat_set = {only_category.strip().lower()}
    elif categories:
        cat_set = {c.strip().lower() for c in categories if c and c.strip()}

    groups: Dict[str, List[Dict[str, Any]]] = {
        "leave": [],
        "wfh": [],
        "comp_off": [],
        "learning_approval": [],
        "reimbursement": [],
    }
    errors: List[str] = []

    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}
        eid = actor.employee_id
        role = actor.role
        dids = await _dept_hr_dept_ids(session, actor) if role == "dept_hr" else []

        if mode in ("awaiting_my_approval", "decided_by_me") and role == "employee":
            return {
                "mode": mode,
                "groups": groups,
                "total": 0,
                "errors": [],
                "notice": "Employees do not have an approval queue or reviewer decision history.",
            }

        def _want(cat: str) -> bool:
            return cat_set is None or cat in cat_set

        def _in_win(dt: Optional[datetime]) -> bool:
            if not (win_start or win_end):
                return True
            if not dt:
                return False
            if win_start and dt < win_start:
                return False
            if win_end and dt > win_end:
                return False
            return True

        # --- Leave Requests ---
        if _want("leave"):
            try:
                q = select(LeaveRequest)
                if mode == "my_pending":
                    q = q.where(LeaveRequest.employee_id == eid, LeaveRequest.status == "pending")
                elif mode == "my_submitted":
                    q = q.where(LeaveRequest.employee_id == eid)
                elif mode == "my_approved_apps":
                    q = q.where(LeaveRequest.employee_id == eid, LeaveRequest.status == "approved")
                elif mode == "my_rejected_apps":
                    q = q.where(LeaveRequest.employee_id == eid, LeaveRequest.status == "rejected")
                elif mode == "team_pending":
                    if role == "manager":
                        q = q.where(LeaveRequest.status == "pending", LeaveRequest.manager_id == eid)
                    elif role == "dept_hr" and dids:
                        q = q.where(LeaveRequest.status == "pending", LeaveRequest.department_id.in_(dids))
                    elif role == "hr_admin":
                        q = q.where(LeaveRequest.status == "pending")
                    else:
                        q = q.where(False)
                elif mode == "awaiting_my_approval":
                    conds = []
                    if role == "manager":
                        conds.append(and_(LeaveRequest.approval_stage == "pending_manager", LeaveRequest.manager_id == eid))
                    elif role == "dept_hr" and dids:
                        conds.append(and_(LeaveRequest.approval_stage.in_(("pending_dept_hr", "pending_hr")), LeaveRequest.department_id.in_(dids)))
                    elif role == "hr_admin":
                        conds.append(LeaveRequest.approval_stage == "pending_hr_admin")
                    q = q.where(LeaveRequest.status == "pending", or_(*conds)) if conds else q.where(False)
                elif mode == "decided_by_me":
                    dec_conds = [
                        LeaveRequest.manager_decided_by == eid,
                        LeaveRequest.hr_decided_by == eid,
                        and_(LeaveRequest.admin_decided_by == eid, LeaveRequest.admin_decision != "recorded"),
                    ]
                    q = q.where(LeaveRequest.employee_id != eid, or_(*dec_conds))

                rows = (await session.execute(q.order_by(LeaveRequest.updated_at.desc()).limit(50))).scalars().all()
                umap = await _users_by_eids(session, {r.employee_id for r in rows})
                for r in rows:
                    my_dec, my_at = None, None
                    if mode == "decided_by_me":
                        for actor_f, dec_f, at_f in (
                            (r.manager_decided_by, r.manager_decision, r.manager_decided_at),
                            (r.hr_decided_by, r.hr_decision, r.hr_decided_at),
                            (r.admin_decided_by, r.admin_decision, r.admin_decided_at),
                        ):
                            if actor_f == eid and dec_f and dec_f != "recorded":
                                my_dec, my_at = dec_f, at_f
                        if decision and my_dec != decision:
                            continue
                        if not _in_win(my_at):
                            continue
                    groups["leave"].append({
                        "id": r.request_id, "applicant": umap.get(r.employee_id, r.employee_id),
                        "dates": f"{r.start_date.isoformat()} to {r.end_date.isoformat()}",
                        "detail": f"{r.leave_type} ({r.working_days:g}d)",
                        "status": r.status, "stage": r.approval_stage,
                        "my_decision": my_dec, "decided_at": _fmt_dt(my_at),
                    })
            except Exception as exc:
                errors.append(f"Leave requests could not be retrieved ({type(exc).__name__}).")

        # --- WFH Requests ---
        if _want("wfh"):
            try:
                q = select(WfhRequest)
                if mode == "my_pending":
                    q = q.where(WfhRequest.employee_id == eid, WfhRequest.status == "pending")
                elif mode == "my_submitted":
                    q = q.where(WfhRequest.employee_id == eid)
                elif mode == "my_approved_apps":
                    q = q.where(WfhRequest.employee_id == eid, WfhRequest.status == "approved")
                elif mode == "my_rejected_apps":
                    q = q.where(WfhRequest.employee_id == eid, WfhRequest.status == "rejected")
                elif mode == "team_pending":
                    if role == "manager":
                        q = q.where(WfhRequest.status == "pending", WfhRequest.manager_id == eid)
                    elif role == "dept_hr" and dids:
                        q = q.where(WfhRequest.status == "pending", WfhRequest.department_id.in_(dids))
                    elif role == "hr_admin":
                        q = q.where(WfhRequest.status == "pending")
                    else:
                        q = q.where(False)
                elif mode == "awaiting_my_approval":
                    conds = []
                    if role == "manager":
                        conds.append(and_(WfhRequest.approval_stage == "pending_manager", WfhRequest.manager_id == eid))
                    elif role == "dept_hr" and dids:
                        conds.append(and_(WfhRequest.approval_stage == "pending_dept_hr", WfhRequest.department_id.in_(dids)))
                    elif role == "hr_admin":
                        conds.append(WfhRequest.approval_stage == "pending_hr_admin")
                    q = q.where(WfhRequest.status == "pending", or_(*conds)) if conds else q.where(False)
                elif mode == "decided_by_me":
                    dec_conds = [
                        WfhRequest.manager_decided_by == eid,
                        WfhRequest.hr_decided_by == eid,
                        and_(WfhRequest.admin_decided_by == eid, WfhRequest.admin_decision != "recorded"),
                    ]
                    q = q.where(WfhRequest.employee_id != eid, or_(*dec_conds))

                rows = (await session.execute(q.order_by(WfhRequest.updated_at.desc()).limit(50))).scalars().all()
                umap = await _users_by_eids(session, {r.employee_id for r in rows})
                for r in rows:
                    my_dec, my_at = None, None
                    if mode == "decided_by_me":
                        for actor_f, dec_f, at_f in (
                            (r.manager_decided_by, r.manager_decision, r.manager_decided_at),
                            (r.hr_decided_by, r.hr_decision, r.hr_decided_at),
                            (r.admin_decided_by, r.admin_decision, r.admin_decided_at),
                        ):
                            if actor_f == eid and dec_f and dec_f != "recorded":
                                my_dec, my_at = dec_f, at_f
                        if decision and my_dec != decision:
                            continue
                        if not _in_win(my_at):
                            continue
                    groups["wfh"].append({
                        "id": r.request_id, "applicant": umap.get(r.employee_id, r.employee_id),
                        "dates": f"{r.start_date.isoformat()}" + (f" to {r.end_date.isoformat()}" if r.end_date != r.start_date else ""),
                        "detail": f"{r.request_type.title()} ({r.working_days:g}d)",
                        "status": r.status, "stage": r.approval_stage,
                        "my_decision": my_dec, "decided_at": _fmt_dt(my_at),
                    })
            except Exception as exc:
                errors.append(f"WFH requests could not be retrieved ({type(exc).__name__}).")

        # --- Comp-Off Claims ---
        if _want("comp_off"):
            try:
                q = select(CompOffClaim)
                if mode == "my_pending":
                    q = q.where(CompOffClaim.employee_id == eid, CompOffClaim.status == "pending")
                elif mode == "my_submitted":
                    q = q.where(CompOffClaim.employee_id == eid)
                elif mode == "my_approved_apps":
                    q = q.where(CompOffClaim.employee_id == eid, CompOffClaim.status == "approved")
                elif mode == "my_rejected_apps":
                    q = q.where(CompOffClaim.employee_id == eid, CompOffClaim.status == "rejected")
                elif mode == "team_pending":
                    if role == "manager":
                        q = q.where(CompOffClaim.status == "pending", CompOffClaim.reviewer_id == eid)
                    elif role == "dept_hr" and dids:
                        q = q.where(CompOffClaim.status == "pending", CompOffClaim.department_id.in_(dids))
                    elif role == "hr_admin":
                        q = q.where(CompOffClaim.status == "pending")
                    else:
                        q = q.where(False)
                elif mode == "awaiting_my_approval":
                    conds = []
                    if role == "manager":
                        conds.append(and_(CompOffClaim.approval_stage == "pending_manager", CompOffClaim.reviewer_id == eid))
                    elif role == "dept_hr" and dids:
                        conds.append(and_(CompOffClaim.approval_stage == "pending_dept_hr", CompOffClaim.department_id.in_(dids)))
                    elif role == "hr_admin":
                        conds.append(CompOffClaim.approval_stage == "pending_hr_admin")
                    q = q.where(CompOffClaim.status == "pending", or_(*conds)) if conds else q.where(False)
                elif mode == "decided_by_me":
                    q = q.where(CompOffClaim.employee_id != eid, CompOffClaim.decided_by == eid)
                    if decision:
                        q = q.where(CompOffClaim.status == decision)
                    if win_start:
                        q = q.where(CompOffClaim.decided_at >= win_start)
                    if win_end:
                        q = q.where(CompOffClaim.decided_at <= win_end)

                rows = (await session.execute(q.order_by(CompOffClaim.updated_at.desc()).limit(50))).scalars().all()
                umap = await _users_by_eids(session, {r.employee_id for r in rows})
                for r in rows:
                    groups["comp_off"].append({
                        "id": r.claim_id, "applicant": umap.get(r.employee_id, r.employee_id),
                        "dates": r.work_date.isoformat(),
                        "detail": f"{r.hours_worked:g}h → {r.calculated_entitlement:g}d",
                        "status": r.status, "stage": r.approval_stage,
                        "my_decision": r.status if mode == "decided_by_me" else None,
                        "decided_at": _fmt_dt(r.decided_at),
                    })
            except Exception as exc:
                errors.append(f"Comp-off claims could not be retrieved ({type(exc).__name__}).")

        # --- Learning Course Approvals ---
        if _want("learning_approval"):
            try:
                q = select(LearningApprovalRequest)
                if mode == "my_pending":
                    q = q.where(LearningApprovalRequest.employee_id == eid, LearningApprovalRequest.status == "pending")
                elif mode == "my_submitted":
                    q = q.where(LearningApprovalRequest.employee_id == eid)
                elif mode == "my_approved_apps":
                    q = q.where(LearningApprovalRequest.employee_id == eid, LearningApprovalRequest.status.in_(("approved", "fulfilled")))
                elif mode == "my_rejected_apps":
                    q = q.where(LearningApprovalRequest.employee_id == eid, LearningApprovalRequest.status == "rejected")
                elif mode == "team_pending":
                    if role == "manager":
                        q = q.where(LearningApprovalRequest.status == "pending", LearningApprovalRequest.reviewer_id == eid)
                    elif role == "dept_hr" and dids:
                        q = q.where(LearningApprovalRequest.status == "pending", LearningApprovalRequest.department_id.in_(dids))
                    elif role == "hr_admin":
                        q = q.where(LearningApprovalRequest.status == "pending")
                    else:
                        q = q.where(False)
                elif mode == "awaiting_my_approval":
                    conds = []
                    if role == "manager":
                        conds.append(and_(LearningApprovalRequest.approval_stage == "pending_manager", LearningApprovalRequest.reviewer_id == eid))
                    elif role == "dept_hr" and dids:
                        conds.append(and_(LearningApprovalRequest.approval_stage == "pending_dept_hr", LearningApprovalRequest.department_id.in_(dids)))
                    elif role == "hr_admin":
                        conds.append(and_(LearningApprovalRequest.approval_stage == "pending_hr_admin", LearningApprovalRequest.employee_id != eid))
                    q = q.where(LearningApprovalRequest.status == "pending", or_(*conds)) if conds else q.where(False)
                elif mode == "decided_by_me":
                    q = q.where(LearningApprovalRequest.employee_id != eid, LearningApprovalRequest.decided_by == eid)
                    if decision == "approved":
                        q = q.where(LearningApprovalRequest.status.in_(("approved", "fulfilled")))
                    elif decision == "rejected":
                        q = q.where(LearningApprovalRequest.status == "rejected")
                    if win_start:
                        q = q.where(LearningApprovalRequest.decided_at >= win_start)
                    if win_end:
                        q = q.where(LearningApprovalRequest.decided_at <= win_end)

                rows = (await session.execute(q.order_by(LearningApprovalRequest.updated_at.desc()).limit(50))).scalars().all()
                umap = await _users_by_eids(session, {r.employee_id for r in rows})
                for r in rows:
                    groups["learning_approval"].append({
                        "id": r.request_id, "applicant": umap.get(r.employee_id, r.employee_id),
                        "dates": str(r.allowance_year),
                        "detail": f"{r.course_name} (INR {paise_to_inr(r.approved_amount_paise or r.estimated_amount_paise)})",
                        "status": r.status, "stage": r.approval_stage,
                        "my_decision": ("approved" if r.status in ("approved", "fulfilled") else r.status) if mode == "decided_by_me" else None,
                        "decided_at": _fmt_dt(r.decided_at),
                    })
            except Exception as exc:
                errors.append(f"Learning course approvals could not be retrieved ({type(exc).__name__}).")

        # --- Reimbursement Claims (HR Admin reviewer; never expose receipt files) ---
        if _want("reimbursement"):
            try:
                q = select(ReimbursementClaim)
                if mode == "my_pending":
                    q = q.where(ReimbursementClaim.employee_id == eid, ReimbursementClaim.status == "pending")
                elif mode == "my_submitted":
                    q = q.where(ReimbursementClaim.employee_id == eid)
                elif mode == "my_approved_apps":
                    q = q.where(ReimbursementClaim.employee_id == eid, ReimbursementClaim.status == "approved")
                elif mode == "my_rejected_apps":
                    q = q.where(ReimbursementClaim.employee_id == eid, ReimbursementClaim.status == "rejected")
                elif mode == "team_pending":
                    if role == "hr_admin":
                        q = q.where(ReimbursementClaim.status == "pending")
                    elif role == "dept_hr" and dids:
                        q = q.where(ReimbursementClaim.status == "pending", ReimbursementClaim.department_id.in_(dids))
                    else:
                        q = q.where(False)
                elif mode == "awaiting_my_approval":
                    if role == "hr_admin":
                        q = q.where(ReimbursementClaim.status == "pending", ReimbursementClaim.employee_id != eid)
                    else:
                        q = q.where(False)
                elif mode == "decided_by_me":
                    q = q.where(ReimbursementClaim.employee_id != eid, ReimbursementClaim.decided_by == eid)
                    if decision:
                        q = q.where(ReimbursementClaim.status == decision)
                    if win_start:
                        q = q.where(ReimbursementClaim.decided_at >= win_start)
                    if win_end:
                        q = q.where(ReimbursementClaim.decided_at <= win_end)

                rows = (await session.execute(q.order_by(ReimbursementClaim.updated_at.desc()).limit(50))).scalars().all()
                umap = await _users_by_eids(session, {r.employee_id for r in rows})
                for r in rows:
                    groups["reimbursement"].append({
                        "id": r.claim_id, "applicant": umap.get(r.employee_id, r.employee_id),
                        "dates": r.expense_date.isoformat(),
                        "detail": f"{r.category.title()} (INR {paise_to_inr(r.approved_amount_paise or r.claimed_amount_paise)})",
                        "status": "Reimbursement Approved" if r.status == "approved" else r.status,
                        "stage": "completed" if r.status == "approved" else r.status,
                        "my_decision": r.status if mode == "decided_by_me" else None,
                        "decided_at": _fmt_dt(r.decided_at),
                    })
            except Exception as exc:
                errors.append(f"Reimbursement claims could not be retrieved ({type(exc).__name__}).")

    total = sum(len(v) for v in groups.values())
    counts_by_category = {k: len(v) for k, v in groups.items()}
    return {
        "mode": mode,
        "decision": decision,
        "date_range_label": win_label,
        "counts_by_category": counts_by_category,
        "groups": groups,
        "total": total,
        "errors": errors,
    }


_LABELS = {
    "leave": "Leave Requests",
    "wfh": "WFH Requests",
    "comp_off": "Comp-Off Claims",
    "learning_approval": "Learning Course Approvals",
    "reimbursement": "Learning Reimbursement Claims",
}


def format_consolidated_markdown(data: Dict[str, Any], *, heading: str) -> str:
    if data.get("error"):
        return f"Unable to retrieve requests: {data['error']}"
    if data.get("notice"):
        return data["notice"]

    groups = data.get("groups") or {}
    errors = data.get("errors") or []
    total = int(data.get("total") or 0)
    is_dec = data.get("mode") == "decided_by_me"
    win = f" · Last {data['days']} days" if data.get("days") else ""

    lines = [f"### {heading}{win} (Total: **{total}**)"]
    if total == 0 and not errors:
        lines.append("\nNo matching records found across Leave, WFH, Comp-Off, Learning Approvals, or Reimbursements.")
    else:
        for key in ("leave", "wfh", "comp_off", "learning_approval", "reimbursement"):
            rows = groups.get(key) or []
            if not rows:
                continue
            lines.append(f"\n**{_LABELS[key]} ({len(rows)})**")
            for r in rows[:15]:
                extra = f" | Decision: `{r['my_decision']}` ({r['decided_at']})" if is_dec and r.get("my_decision") else f" | Status: `{r['status']}` (`{r['stage']}`)"
                lines.append(f"- **{r['id']}** — {r['applicant']} | {r['dates']} | {r['detail']}{extra}")
    if errors:
        lines.append("\n**Partial retrieval warning:** " + " ".join(errors))
    return "\n".join(lines)
