"""Holiday work authorization & Compensatory Off (Comp-off) workflow service (Phase 2C).

Policy basis (read directly from pgvector knowledge base):
  - HR-03 §3.6: Work on a published holiday or weekly off with prior manager approval:
      >= 4 hours -> 0.5 day, >= 8 hours -> 1.0 day, < 4 hours -> 0 (ineligible).
      Submit proof of work within 5 working days.
      Approved compensatory off must be used within 60 calendar days.
  - HR-12 §12.9: Holidays are never automatically credited as Comp-off.

Documented application design decisions:
  - The 60-calendar-day expiry clock starts from the claim approval/credit date
    (HR-03 §3.6 states "Approved compensatory off must be used within 60 calendar days").
  - Approval hierarchy extends HR-03 + HR-11 consistently across all 4 roles:
      employee -> assigned manager
      manager  -> assigned dept_hr
      dept_hr  -> hr_admin
      hr_admin -> direct validated & audited personal recording
  - Comp-off credits are consumed earliest-expiry-first (FEFO) via existing Leave (`CO`) requests.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.leave_policy import get_office_holidays_for_year, working_days_notice_between
from core.timeutil import parse_date, reference_today
from db.leave_workflow_service import create_pending_confirmation
from db.mcp_admin_service import _consume_confirmation, _finalize_confirmation
from db.models import (
    AuditLog,
    CompOffClaim,
    CompOffCredit,
    Department,
    HolidayWorkAuthorization,
    Notification,
    User,
)
from db.session import get_session

COMP_OFF_CLAIM_DEADLINE_WORKING_DAYS = 5
COMP_OFF_EXPIRY_CALENDAR_DAYS = 60


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def calculate_entitlement(hours_worked: float) -> float:
    """Deterministic HR-03 §3.6 entitlement: >=8h -> 1.0, >=4h -> 0.5, <4h -> 0.0."""
    h = float(hours_worked or 0.0)
    if h >= 8.0:
        return 1.0
    if h >= 4.0:
        return 0.5
    return 0.0


def is_holiday_or_weekend(work_date: date, office: Optional[str]) -> Tuple[bool, str]:
    """Return (is_eligible_day, description) using the employee's office holiday calendar."""
    if work_date.weekday() >= 5:
        return True, f"Weekly off ({work_date.strftime('%A')})"
    hols, _ = get_office_holidays_for_year(work_date.year, office)
    if work_date in hols:
        return True, f"Office holiday: {hols[work_date]}"
    return False, f"{work_date.isoformat()} is a regular working day for {office or 'company'} office"


async def _next_id(session: AsyncSession, model, col, prefix: str, year: int) -> str:
    full_prefix = f"{prefix}-{str(year)[-2:]}"
    rows = (await session.execute(select(col).where(col.like(f"{full_prefix}%")))).scalars().all()
    max_seq = 0
    for rid in rows:
        tail = rid[len(full_prefix):]
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{full_prefix}{max_seq + 1:03d}"


async def _dept_hr_dept_ids(session: AsyncSession, user: User) -> List[str]:
    rows = (
        await session.execute(
            select(Department.id).where(Department.hr_user_id == user.id, Department.is_active.is_(True))
        )
    ).scalars().all()
    return list(rows)


async def _find_dept_hr(session: AsyncSession, dept_id: Optional[str]) -> Optional[User]:
    if not dept_id:
        return None
    dept = await session.get(Department, dept_id)
    if not dept or not dept.hr_user_id:
        return None
    hr = await session.get(User, dept.hr_user_id)
    return hr if (hr and hr.is_active) else None


async def _find_hr_admin(session: AsyncSession) -> Optional[User]:
    rows = (
        await session.execute(
            select(User).where(User.role == "hr_admin", User.is_active.is_(True)).order_by(User.created_at.asc())
        )
    ).scalars().all()
    return rows[0] if rows else None


async def _users_by_eids(session: AsyncSession, eids: set) -> Dict[str, User]:
    clean = {e for e in eids if e}
    if not clean:
        return {}
    rows = (await session.execute(select(User).where(User.employee_id.in_(clean)))).scalars().all()
    return {u.employee_id: u for u in rows}


def _notify(session: AsyncSession, user_id: str, kind: str, title: str, body: str, ref_id: str, dedup_key: str) -> None:
    session.add(
        Notification(user_id=user_id, kind=kind, title=title, body=body, reference_id=ref_id, dedup_key=dedup_key)
    )


def _audit(
    session: AsyncSession,
    *,
    actor_user_id: str,
    target_user_id: Optional[str],
    department_id: Optional[str],
    entity_type: str,
    entity_id: str,
    action: str,
    changes: Dict[str, Any],
) -> None:
    session.add(
        AuditLog(
            actor_user_id=actor_user_id,
            target_user_id=target_user_id,
            target_department_id=department_id,
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            changes=changes,
        )
    )


def _serialize_auth(a: HolidayWorkAuthorization, umap: Dict[str, User]) -> Dict[str, Any]:
    emp = umap.get(a.employee_id)
    by = umap.get(a.authorized_by)
    return {
        "auth_id": a.auth_id,
        "employee_id": a.employee_id,
        "employee_name": emp.name if emp else a.employee_id,
        "work_date": a.work_date.isoformat(),
        "reason": a.reason or "",
        "authorized_by": a.authorized_by,
        "authorized_by_name": by.name if by else a.authorized_by,
        "authorized_by_role": a.authorized_by_role,
        "status": a.status,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


def _serialize_claim(c: CompOffClaim, umap: Dict[str, User]) -> Dict[str, Any]:
    emp = umap.get(c.employee_id)
    rev = umap.get(c.reviewer_id) if c.reviewer_id else None
    dec = umap.get(c.decided_by) if c.decided_by else None
    return {
        "claim_id": c.claim_id,
        "employee_id": c.employee_id,
        "employee_name": emp.name if emp else c.employee_id,
        "department": emp.department if emp else None,
        "applicant_role": c.applicant_role,
        "work_date": c.work_date.isoformat(),
        "authorization_ref": c.authorization_ref,
        "hours_worked": float(c.hours_worked),
        "calculated_entitlement": float(c.calculated_entitlement),
        "reason": c.reason or "",
        "status": c.status,
        "approval_stage": c.approval_stage,
        "reviewer_id": c.reviewer_id,
        "reviewer_name": rev.name if rev else None,
        "decided_by": c.decided_by,
        "decided_by_name": dec.name if dec else None,
        "decided_at": c.decided_at.isoformat() if c.decided_at else None,
        "rejection_reason": c.rejection_reason,
        "submitted_date": c.submitted_date.isoformat() if c.submitted_date else None,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


# --------------------------------------------------------------------------
# 1. Holiday-Work Prior Authorization
# --------------------------------------------------------------------------


async def authorize_holiday_work(
    actor_id: str,
    *,
    employee_ref: str,
    work_date: date,
    reason: str = "",
) -> Dict[str, Any]:
    """Create a lightweight prior authorization record (`HWA-27001`) for weekend/holiday work."""
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        if actor.role == "employee":
            return {"ok": False, "unauthorized": True, "error": "Employees cannot authorize holiday work."}

        from db.user_repository import resolve_user
        target, _ = await resolve_user(session, employee_ref, actor)
        if not target or not target.is_active:
            return {"ok": False, "error": f"Active employee '{employee_ref}' not found."}

        # Enforce 4-role hierarchy
        ok = False
        if actor.role == "manager" and target.role == "employee" and target.manager_id == actor.employee_id:
            ok = True
        elif actor.role == "dept_hr" and target.role == "manager" and target.department_id in await _dept_hr_dept_ids(session, actor):
            ok = True
        elif actor.role == "hr_admin" and target.role in ("dept_hr", "hr_admin"):
            ok = True
        if not ok:
            return {"ok": False, "unauthorized": True, "error": "You are not authorized to pre-authorize holiday work for this user."}

        is_off, day_desc = is_holiday_or_weekend(work_date, target.office)
        if not is_off:
            return {"ok": False, "error": f"Invalid holiday-work date: {day_desc}. Only weekends and office holidays qualify."}
        if work_date <= reference_today():
            return {
                "ok": False,
                "error": (
                    f"Prior authorization required: {work_date.isoformat()} is today or in the past. "
                    "HR-03 §3.6 requires obtaining prior authorization before the weekend or holiday work date."
                ),
            }

        existing = (
            await session.execute(
                select(HolidayWorkAuthorization).where(
                    HolidayWorkAuthorization.employee_id == target.employee_id,
                    HolidayWorkAuthorization.work_date == work_date,
                    HolidayWorkAuthorization.status.in_(("authorized", "used")),
                )
            )
        ).scalar_one_or_none()
        if existing:
            return {"ok": False, "error": f"Active authorization {existing.auth_id} already exists for {target.employee_id} on {work_date.isoformat()}."}

        auth_id = await _next_id(session, HolidayWorkAuthorization, HolidayWorkAuthorization.auth_id, "HWA", work_date.year)
        row = HolidayWorkAuthorization(
            auth_id=auth_id,
            employee_id=target.employee_id,
            department_id=target.department_id,
            work_date=work_date,
            reason=(reason or "").strip() or day_desc,
            authorized_by=actor.employee_id,
            authorized_by_role=actor.role,
            status="authorized",
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)

        if target.id != actor.id:
            _notify(
                session, target.id, "comp_off_authorized",
                f"Holiday work authorized ({auth_id})",
                f"{actor.name} authorized holiday/weekend work on {work_date.isoformat()} ({day_desc}). Reference: {auth_id}.",
                auth_id, f"hwa:{auth_id}:{target.id}",
            )
        _audit(
            session, actor_user_id=actor.id, target_user_id=target.id, department_id=target.department_id,
            entity_type="holiday_work_auth", entity_id=auth_id, action="holiday_work_authorized",
            changes={"work_date": work_date.isoformat(), "reason": row.reason},
        )
        umap = {target.employee_id: target, actor.employee_id: actor}
        return {"ok": True, "authorization": _serialize_auth(row, umap)}


async def list_holiday_work_authorizations(actor_id: str, *, scope: str = "mine") -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}
        q = select(HolidayWorkAuthorization)
        if scope == "mine" or actor.role == "employee":
            q = q.where(HolidayWorkAuthorization.employee_id == actor.employee_id)
        elif actor.role == "manager":
            dr = (await session.execute(select(User.employee_id).where(User.manager_id == actor.employee_id))).scalars().all()
            q = q.where(HolidayWorkAuthorization.employee_id.in_(list(dr) + [actor.employee_id]))
        elif actor.role == "dept_hr":
            dids = await _dept_hr_dept_ids(session, actor)
            q = q.where(or_(HolidayWorkAuthorization.employee_id == actor.employee_id, HolidayWorkAuthorization.department_id.in_(dids) if dids else False))
        rows = (await session.execute(q.order_by(HolidayWorkAuthorization.work_date.desc()).limit(100))).scalars().all()
        eids = {r.employee_id for r in rows} | {r.authorized_by for r in rows}
        umap = await _users_by_eids(session, eids)
        return {"authorizations": [_serialize_auth(r, umap) for r in rows]}


# --------------------------------------------------------------------------
# 2. Comp-Off Balance & Dynamic Expiry (No background scheduler needed)
# --------------------------------------------------------------------------


async def _compute_balance_in_session(
    session: AsyncSession, emp: User, *, as_of: date
) -> Dict[str, Any]:
    rows = (
        await session.execute(
            select(CompOffCredit)
            .where(CompOffCredit.employee_id == emp.employee_id)
            .order_by(CompOffCredit.expires_at.asc(), CompOffCredit.id.asc())
        )
    ).scalars().all()

    earned = 0.0
    used = 0.0
    reserved = 0.0
    available = 0.0
    expired = 0.0
    credits_out: List[Dict[str, Any]] = []

    for c in rows:
        rem = float(c.remaining_days)
        res = float(c.reserved_days)
        usd = float(c.used_days)
        cred = float(c.credited_days)
        earned += cred
        used += usd
        is_exp = c.expires_at < as_of
        if is_exp:
            # Remaining un-used days past expiry cannot be utilized
            expired += max(0.0, rem)
            avail_c = 0.0
        else:
            reserved += res
            avail_c = max(0.0, round(rem - res, 2))
            available += avail_c
        credits_out.append({
            "id": c.id,
            "source_claim_id": c.source_claim_id,
            "work_date": c.work_date.isoformat(),
            "credited_days": cred,
            "used_days": usd,
            "reserved_days": res,
            "remaining_days": rem,
            "available_days": avail_c,
            "approved_date": c.approved_date.isoformat(),
            "expires_at": c.expires_at.isoformat(),
            "expired": is_exp,
        })

    return {
        "employee_id": emp.employee_id,
        "employee_name": emp.name,
        "as_of": as_of.isoformat(),
        "earned_days": round(earned, 2),
        "available_days": round(available, 2),
        "reserved_days": round(reserved, 2),
        "used_days": round(used, 2),
        "expired_days": round(expired, 2),
        "expiry_rule": "Approved Comp-off expires 60 calendar days from approval date (HR-03 §3.6 design decision).",
        "credits": credits_out,
    }


async def get_comp_off_balance(
    actor_id: str,
    *,
    as_of: Optional[date] = None,
    target_employee: Optional[str] = None,
) -> Dict[str, Any]:
    ref_d = as_of or reference_today()
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}
        target = actor
        if target_employee and target_employee.strip().lower() not in ("me", "myself", "self", actor.employee_id.lower(), actor.name.lower()):
            if actor.role == "employee":
                return {"unauthorized": True, "error": "Employees can only view their own Comp-off balance."}
            from db.user_repository import resolve_user
            m, _ = await resolve_user(session, target_employee, actor)
            if not m:
                return {"error": f"Employee '{target_employee}' not found."}
            if actor.role == "manager" and m.manager_id != actor.employee_id and m.id != actor.id:
                return {"unauthorized": True, "error": "Managers can only view direct reports' Comp-off balance."}
            if actor.role == "dept_hr":
                dids = await _dept_hr_dept_ids(session, actor)
                if m.id != actor.id and m.department_id not in dids:
                    return {"unauthorized": True, "error": "Department HR can only view assigned department employees."}
            target = m
        return await _compute_balance_in_session(session, target, as_of=ref_d)


# --------------------------------------------------------------------------
# 3. FEFO Credit Reservation / Commit / Release (Called by Leave Workflow)
# --------------------------------------------------------------------------


async def reserve_comp_off_credits(
    session: AsyncSession, employee_id: str, *, days_needed: float, leave_end_date: date
) -> List[Dict[str, Any]]:
    """Lock and reserve earliest-expiring unexpired credits as of `leave_end_date`. Raises ValueError if insufficient."""
    rows = (
        await session.execute(
            select(CompOffCredit)
            .where(
                CompOffCredit.employee_id == employee_id,
                CompOffCredit.expires_at >= leave_end_date,
            )
            .order_by(CompOffCredit.expires_at.asc(), CompOffCredit.id.asc())
            .with_for_update()
        )
    ).scalars().all()

    total_avail = sum(max(0.0, float(c.remaining_days) - float(c.reserved_days)) for c in rows)
    if total_avail + 1e-6 < float(days_needed):
        raise ValueError(
            f"Insufficient unexpired Comp-off balance for leave ending {leave_end_date.isoformat()}: "
            f"{round(total_avail, 2)} day(s) available, {days_needed} requested."
        )

    remaining_to_take = float(days_needed)
    allocations: List[Dict[str, Any]] = []
    for c in rows:
        if remaining_to_take <= 1e-6:
            break
        avail = round(max(0.0, float(c.remaining_days) - float(c.reserved_days)), 2)
        if avail <= 0:
            continue
        take = round(min(avail, remaining_to_take), 2)
        c.reserved_days = round(float(c.reserved_days) + take, 2)
        allocations.append({"credit_id": c.id, "days": take, "expires_at": c.expires_at.isoformat()})
        remaining_to_take = round(remaining_to_take - take, 2)
    return allocations


async def commit_comp_off_credits(session: AsyncSession, allocations: Optional[List[Dict[str, Any]]]) -> None:
    """Deduct previously reserved Comp-off credits upon final leave approval."""
    for item in allocations or []:
        cid = item.get("credit_id")
        days = float(item.get("days") or 0.0)
        if not cid or days <= 0:
            continue
        c = (
            await session.execute(select(CompOffCredit).where(CompOffCredit.id == int(cid)).with_for_update())
        ).scalar_one_or_none()
        if c:
            c.reserved_days = round(max(0.0, float(c.reserved_days) - days), 2)
            c.remaining_days = round(max(0.0, float(c.remaining_days) - days), 2)
            c.used_days = round(float(c.used_days) + days, 2)


async def release_comp_off_credits(session: AsyncSession, allocations: Optional[List[Dict[str, Any]]]) -> None:
    """Release reserved Comp-off credits on leave rejection or cancellation."""
    for item in allocations or []:
        cid = item.get("credit_id")
        days = float(item.get("days") or 0.0)
        if not cid or days <= 0:
            continue
        c = (
            await session.execute(select(CompOffCredit).where(CompOffCredit.id == int(cid)).with_for_update())
        ).scalar_one_or_none()
        if c:
            c.reserved_days = round(max(0.0, float(c.reserved_days) - days), 2)


# --------------------------------------------------------------------------
# 4. Comp-Off Claims Submission, Approval, Rejection, Cancellation & Queries
# --------------------------------------------------------------------------


async def _validate_claim_in_session(
    session: AsyncSession,
    emp: User,
    *,
    work_date: date,
    hours_worked: float,
    authorization_ref: str,
) -> Tuple[Optional[HolidayWorkAuthorization], float, Optional[str]]:
    today = reference_today()
    entitlement = calculate_entitlement(hours_worked)
    if hours_worked <= 0 or hours_worked > 24:
        return None, 0.0, "Hours worked must be between 0.5 and 24."
    if entitlement <= 0.0:
        return None, 0.0, f"Working {hours_worked:g} hour(s) does not qualify for Comp-off (minimum 4 hours for 0.5 day, 8 hours for 1.0 day per HR-03 §3.6)."

    is_off, day_desc = is_holiday_or_weekend(work_date, emp.office)
    if not is_off:
        return None, 0.0, f"{day_desc}. Comp-off applies only to published office holidays and weekly offs (HR-03 §3.6)."

    if work_date > today:
        return None, 0.0, f"Work date {work_date.isoformat()} is in the future. Submit claims only after completing the holiday/weekend work."

    delay_wd = working_days_notice_between(work_date, today, office=emp.office)
    if delay_wd > COMP_OFF_CLAIM_DEADLINE_WORKING_DAYS:
        return None, 0.0, (
            f"Claim deadline exceeded: {delay_wd} working day(s) have passed since {work_date.isoformat()}. "
            f"HR-03 §3.6 requires submitting Comp-off claims within {COMP_OFF_CLAIM_DEADLINE_WORKING_DAYS} working days."
        )

    dup = (
        await session.execute(
            select(CompOffClaim).where(
                CompOffClaim.employee_id == emp.employee_id,
                CompOffClaim.work_date == work_date,
                CompOffClaim.status.in_(("pending", "approved")),
            )
        )
    ).scalar_one_or_none()
    if dup:
        return None, 0.0, f"A Comp-off claim ({dup.claim_id}, {dup.status}) already exists for {work_date.isoformat()}."

    auth_key = (authorization_ref or "").strip().upper()
    if not auth_key:
        return None, 0.0, "A prior holiday-work authorization reference (e.g., HWA-27001) is required per HR-03 §3.6."
    auth = (
        await session.execute(
            select(HolidayWorkAuthorization).where(HolidayWorkAuthorization.auth_id == auth_key).with_for_update()
        )
    ).scalar_one_or_none()
    if not auth:
        return None, 0.0, f"Prior holiday-work authorization '{auth_key}' was not found."
    if auth.employee_id != emp.employee_id:
        return None, 0.0, f"Authorization '{auth_key}' does not belong to your employee profile."
    if auth.work_date != work_date:
        return None, 0.0, f"Authorization '{auth_key}' is for {auth.work_date.isoformat()}, not {work_date.isoformat()}."
    if auth.status != "authorized":
        return None, 0.0, f"Authorization '{auth_key}' is already '{auth.status}' and cannot be reused."

    return auth, entitlement, None


async def submit_comp_off_claim(
    actor_id: str,
    *,
    work_date: date,
    hours_worked: float,
    authorization_ref: str,
    reason: str = "",
) -> Dict[str, Any]:
    async with get_session() as session:
        emp = (await session.execute(select(User).where(User.id == actor_id).with_for_update())).scalar_one_or_none()
        if not emp or not emp.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}

        auth, entitlement, err = await _validate_claim_in_session(
            session, emp, work_date=work_date, hours_worked=hours_worked, authorization_ref=authorization_ref
        )
        if err or not auth:
            return {"ok": False, "error": err or "Invalid Comp-off claim."}

        cid = await _next_id(session, CompOffClaim, CompOffClaim.claim_id, "CO", work_date.year)
        today = reference_today()

        if emp.role == "hr_admin":
            claim = CompOffClaim(
                claim_id=cid, employee_id=emp.employee_id, applicant_role=emp.role,
                department_id=emp.department_id, work_date=work_date, authorization_ref=auth.auth_id,
                hours_worked=float(hours_worked), calculated_entitlement=entitlement,
                reason=(reason or "").strip(), status="approved", approval_stage="completed",
                decided_by=emp.employee_id, decided_at=_utc_now(), submitted_date=today,
            )
            session.add(claim)
            auth.status = "used"
            await session.flush()
            credit = CompOffCredit(
                employee_id=emp.employee_id, source_claim_id=cid, work_date=work_date,
                credited_days=entitlement, remaining_days=entitlement, reserved_days=0.0, used_days=0.0,
                approved_date=today, expires_at=today + timedelta(days=COMP_OFF_EXPIRY_CALENDAR_DAYS),
            )
            session.add(credit)
            await session.flush()
            await session.refresh(claim)
            _audit(
                session, actor_user_id=emp.id, target_user_id=emp.id, department_id=emp.department_id,
                entity_type="comp_off_claim", entity_id=cid, action="comp_off_admin_recorded",
                changes={"work_date": work_date.isoformat(), "hours": hours_worked, "credited_days": entitlement, "expires_at": credit.expires_at.isoformat()},
            )
            return {"ok": True, "claim": _serialize_claim(claim, {emp.employee_id: emp}), "expires_at": credit.expires_at.isoformat()}

        if emp.role == "employee":
            if not emp.manager_id:
                return {"ok": False, "error": "No reporting manager assigned. Contact Department HR."}
            rev = (await session.execute(select(User).where(User.employee_id == emp.manager_id, User.is_active.is_(True)))).scalar_one_or_none()
            stage = "pending_manager"
        elif emp.role == "manager":
            rev = await _find_dept_hr(session, emp.department_id)
            stage = "pending_dept_hr"
        else:
            rev = await _find_hr_admin(session)
            stage = "pending_hr_admin"

        if not rev:
            return {"ok": False, "error": "No active authorized reviewer found for your Comp-off claim."}

        claim = CompOffClaim(
            claim_id=cid, employee_id=emp.employee_id, applicant_role=emp.role,
            department_id=emp.department_id, work_date=work_date, authorization_ref=auth.auth_id,
            hours_worked=float(hours_worked), calculated_entitlement=entitlement,
            reason=(reason or "").strip(), status="pending", approval_stage=stage,
            reviewer_id=rev.employee_id, submitted_date=today,
        )
        session.add(claim)
        await session.flush()
        await session.refresh(claim)

        _notify(
            session, rev.id, "comp_off_submitted",
            f"Comp-off claim {cid} from {emp.name}",
            f"{emp.name} claimed {entitlement:g} day(s) Comp-off for {hours_worked:g}h worked on {work_date.isoformat()} (Auth: {auth.auth_id}).",
            cid, f"co_sub:{cid}:{rev.id}",
        )
        _audit(
            session, actor_user_id=emp.id, target_user_id=emp.id, department_id=emp.department_id,
            entity_type="comp_off_claim", entity_id=cid, action="comp_off_submitted",
            changes={"work_date": work_date.isoformat(), "hours": hours_worked, "entitlement": entitlement, "auth_ref": auth.auth_id},
        )
        return {"ok": True, "claim": _serialize_claim(claim, {emp.employee_id: emp, rev.employee_id: rev})}


async def decide_comp_off_claim(
    actor_id: str,
    *,
    claim_id: str,
    decision: str,  # approve | reject
    reason: str = "",
) -> Dict[str, Any]:
    dec = (decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        return {"ok": False, "error": "Decision must be 'approve' or 'reject'."}
    if dec == "reject" and not (reason or "").strip():
        return {"ok": False, "error": "A rejection reason is required."}

    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        claim = (
            await session.execute(select(CompOffClaim).where(CompOffClaim.claim_id == claim_id).with_for_update())
        ).scalar_one_or_none()
        if not claim:
            return {"ok": False, "error": f"Comp-off claim '{claim_id}' not found."}
        if claim.status != "pending":
            return {"ok": False, "error": f"Comp-off claim '{claim_id}' is already {claim.status}."}
        if claim.employee_id == actor.employee_id:
            return {"ok": False, "unauthorized": True, "error": "You cannot approve or reject your own Comp-off claim."}

        stage = claim.approval_stage
        ok_auth = (
            (stage == "pending_manager" and actor.role == "manager" and claim.reviewer_id == actor.employee_id)
            or (stage == "pending_dept_hr" and actor.role == "dept_hr" and claim.department_id in await _dept_hr_dept_ids(session, actor))
            or (stage == "pending_hr_admin" and actor.role == "hr_admin")
        )
        if not ok_auth:
            return {"ok": False, "unauthorized": True, "error": f"Not authorized to {dec} claim '{claim_id}' at stage '{stage}'."}

        emp = (await session.execute(select(User).where(User.employee_id == claim.employee_id))).scalar_one_or_none()
        now = _utc_now()
        today = reference_today()

        if dec == "reject":
            claim.status = "rejected"
            claim.approval_stage = "rejected"
            claim.decided_by = actor.employee_id
            claim.decided_at = now
            claim.rejection_reason = reason.strip()
            await session.flush()
            await session.refresh(claim)
            if emp:
                _notify(
                    session, emp.id, "comp_off_rejected",
                    f"Comp-off claim {claim.claim_id} rejected",
                    f"Your Comp-off claim for {claim.work_date.isoformat()} was rejected by {actor.name}. Reason: {claim.rejection_reason}",
                    claim.claim_id, f"co_rej:{claim.claim_id}:{actor.id}",
                )
            _audit(
                session, actor_user_id=actor.id, target_user_id=emp.id if emp else None, department_id=claim.department_id,
                entity_type="comp_off_claim", entity_id=claim.claim_id, action="comp_off_rejected",
                changes={"reason": claim.rejection_reason},
            )
            umap = await _users_by_eids(session, {claim.employee_id, claim.reviewer_id, claim.decided_by})
            return {"ok": True, "claim": _serialize_claim(claim, umap)}

        # Exact-once credit check
        existing_credit = (
            await session.execute(select(CompOffCredit).where(CompOffCredit.source_claim_id == claim.claim_id))
        ).scalar_one_or_none()
        if existing_credit:
            return {"ok": False, "error": f"Comp-off claim '{claim.claim_id}' was already credited."}

        auth = (
            await session.execute(
                select(HolidayWorkAuthorization).where(HolidayWorkAuthorization.auth_id == claim.authorization_ref).with_for_update()
            )
        ).scalar_one_or_none()
        if not auth or auth.status != "authorized":
            return {"ok": False, "error": f"Prior authorization '{claim.authorization_ref}' is no longer valid."}

        entitlement = calculate_entitlement(claim.hours_worked)
        if entitlement <= 0.0:
            return {"ok": False, "error": "Claimed hours do not qualify for Comp-off."}

        claim.status = "approved"
        claim.approval_stage = "completed"
        claim.calculated_entitlement = entitlement
        claim.decided_by = actor.employee_id
        claim.decided_at = now
        auth.status = "used"

        expires_at = today + timedelta(days=COMP_OFF_EXPIRY_CALENDAR_DAYS)
        credit = CompOffCredit(
            employee_id=claim.employee_id, source_claim_id=claim.claim_id, work_date=claim.work_date,
            credited_days=entitlement, remaining_days=entitlement, reserved_days=0.0, used_days=0.0,
            approved_date=today, expires_at=expires_at,
        )
        session.add(credit)
        await session.flush()
        await session.refresh(claim)

        if emp:
            _notify(
                session, emp.id, "comp_off_approved",
                f"Comp-off claim {claim.claim_id} approved",
                f"Earned {entitlement:g} Comp-off day(s) for {claim.work_date.isoformat()}. Valid until {expires_at.isoformat()}.",
                claim.claim_id, f"co_app:{claim.claim_id}:{actor.id}",
            )
        _audit(
            session, actor_user_id=actor.id, target_user_id=emp.id if emp else None, department_id=claim.department_id,
            entity_type="comp_off_claim", entity_id=claim.claim_id, action="comp_off_approved",
            changes={"credited_days": entitlement, "expires_at": expires_at.isoformat()},
        )
        umap = await _users_by_eids(session, {claim.employee_id, claim.reviewer_id, claim.decided_by})
        return {"ok": True, "claim": _serialize_claim(claim, umap), "expires_at": expires_at.isoformat()}


async def cancel_comp_off_claim(actor_id: str, *, claim_id: str, reason: str = "") -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        claim = (
            await session.execute(select(CompOffClaim).where(CompOffClaim.claim_id == claim_id).with_for_update())
        ).scalar_one_or_none()
        if not claim:
            return {"ok": False, "error": f"Comp-off claim '{claim_id}' not found."}
        if claim.employee_id != actor.employee_id and actor.role != "hr_admin":
            return {"ok": False, "unauthorized": True, "error": "You can only cancel your own pending Comp-off claim."}
        if claim.status != "pending":
            return {"ok": False, "error": f"Only pending claims can be cancelled (current status: {claim.status})."}
        claim.status = "cancelled"
        claim.approval_stage = "cancelled"
        claim.rejection_reason = (reason or "").strip() or "Withdrawn by applicant."
        await session.flush()
        await session.refresh(claim)
        _audit(
            session, actor_user_id=actor.id, target_user_id=actor.id, department_id=claim.department_id,
            entity_type="comp_off_claim", entity_id=claim.claim_id, action="comp_off_cancelled",
            changes={"reason": claim.rejection_reason},
        )
        umap = await _users_by_eids(session, {claim.employee_id, claim.reviewer_id})
        return {"ok": True, "claim": _serialize_claim(claim, umap)}


async def get_comp_off_claims(
    actor_id: str,
    *,
    scope: str = "mine",
    status: Optional[str] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}
        sc = (scope or "mine").strip().lower()
        q = select(CompOffClaim)
        if sc == "mine":
            q = q.where(CompOffClaim.employee_id == actor.employee_id)
        elif sc == "approvals":
            if actor.role == "employee":
                return {"unauthorized": True, "error": "Employees do not have a Comp-off approval queue."}
            conds = []
            if actor.role == "manager":
                conds.append(and_(CompOffClaim.approval_stage == "pending_manager", CompOffClaim.reviewer_id == actor.employee_id))
            elif actor.role == "dept_hr":
                dids = await _dept_hr_dept_ids(session, actor)
                if dids:
                    conds.append(and_(CompOffClaim.approval_stage == "pending_dept_hr", CompOffClaim.department_id.in_(dids)))
            elif actor.role == "hr_admin":
                conds.append(CompOffClaim.approval_stage == "pending_hr_admin")
            if not conds:
                return {"scope": sc, "count": 0, "claims": []}
            q = q.where(CompOffClaim.status == "pending", or_(*conds))
        elif sc in ("team", "all"):
            if actor.role == "employee":
                return {"unauthorized": True, "error": "Employees can only view their own Comp-off claims."}
            if actor.role == "manager":
                dr = (await session.execute(select(User.employee_id).where(User.manager_id == actor.employee_id))).scalars().all()
                q = q.where(CompOffClaim.employee_id.in_(list(dr) + [actor.employee_id]))
            elif actor.role == "dept_hr":
                dids = await _dept_hr_dept_ids(session, actor)
                q = q.where(or_(CompOffClaim.employee_id == actor.employee_id, CompOffClaim.department_id.in_(dids) if dids else False))
        else:
            return {"error": f"Unknown scope '{scope}'. Use mine, approvals, or team."}

        if status and status.strip().lower() in ("pending", "approved", "rejected", "cancelled"):
            q = q.where(CompOffClaim.status == status.strip().lower())
        rows = (await session.execute(q.order_by(CompOffClaim.created_at.desc()).limit(limit))).scalars().all()
        eids = {r.employee_id for r in rows} | {r.reviewer_id for r in rows if r.reviewer_id} | {r.decided_by for r in rows if r.decided_by}
        umap = await _users_by_eids(session, eids)
        return {"scope": sc, "count": len(rows), "claims": [_serialize_claim(r, umap) for r in rows]}


# --------------------------------------------------------------------------
# 5. Confirmation-Gated MCP Prepare / Execute Wrappers
# --------------------------------------------------------------------------


async def prepare_comp_off_claim(
    actor_id: str,
    *,
    thread_id: Optional[str],
    work_date: Optional[str],
    hours_worked: Optional[float],
    authorization_ref: Optional[str],
    reason: str = "",
) -> Dict[str, Any]:
    wd = parse_date(work_date) if work_date else None
    if not wd:
        return {"ok": False, "error": "Please specify the holiday/weekend work date (YYYY-MM-DD)."}
    if hours_worked is None:
        return {"ok": False, "error": "Please specify how many hours you worked (e.g., 4 or 8)."}
    if not (authorization_ref or "").strip():
        return {"ok": False, "error": "Please provide your prior holiday-work authorization reference (e.g., HWA-27001)."}

    async with get_session() as session:
        emp = await session.get(User, actor_id)
        if not emp or not emp.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        auth, ent, err = await _validate_claim_in_session(
            session, emp, work_date=wd, hours_worked=float(hours_worked), authorization_ref=authorization_ref
        )
    if err or not auth:
        return {"ok": False, "error": err or "Unable to validate Comp-off claim."}

    payload = {
        "work_date": wd.isoformat(),
        "hours_worked": float(hours_worked),
        "authorization_ref": auth.auth_id,
        "reason": (reason or "").strip(),
    }
    preview_text = (
        "### Comp-Off Claim Preview (Confirmation Required)\n"
        f"- **Holiday/weekend date:** {wd.isoformat()}\n"
        f"- **Hours worked:** {float(hours_worked):g}\n"
        f"- **Calculated entitlement:** {ent:g} day(s)\n"
        f"- **Authorization ref:** {auth.auth_id}\n"
        f"- **Reason:** {payload['reason'] or 'Not specified'}\n\n"
        "No claim has been submitted yet. Reply **Confirm** to submit, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type="submit_comp_off_claim",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "submit_comp_off_claim", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def submit_comp_off_claim_tx(
    actor_id: str,
    *,
    work_date: str,
    hours_worked: float,
    authorization_ref: str,
    reason: str = "",
    confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    wd = parse_date(work_date)
    if not wd:
        return {"error": "Invalid work_date."}
    payload = {
        "work_date": wd.isoformat(),
        "hours_worked": float(hours_worked),
        "authorization_ref": (authorization_ref or "").strip().upper(),
        "reason": (reason or "").strip(),
    }
    check = await _consume_confirmation(actor_id, "submit_comp_off_claim", confirmation_id, payload)
    if not check.get("ok"):
        return check
    res = await submit_comp_off_claim(
        actor_id, work_date=wd, hours_worked=payload["hours_worked"],
        authorization_ref=payload["authorization_ref"], reason=payload["reason"],
    )
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to submit Comp-off claim.")}


async def prepare_comp_off_decision(
    actor_id: str, *, action: str, claim_id: Optional[str], reason: str = "", thread_id: Optional[str] = None
) -> Dict[str, Any]:
    if not claim_id:
        return {"ok": False, "error": "Please specify the Comp-off claim ID (e.g., CO-27001)."}
    if action == "reject_comp_off_claim" and not (reason or "").strip():
        return {"ok": False, "error": "A rejection reason is required."}
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        c = await session.get(CompOffClaim, claim_id)
        if not actor or not c:
            return {"ok": False, "error": f"Comp-off claim '{claim_id}' not found."}
        if c.status != "pending":
            return {"ok": False, "error": f"Claim '{claim_id}' is already {c.status}."}
        if c.employee_id == actor.employee_id:
            return {"ok": False, "unauthorized": True, "error": "You cannot approve or reject your own claim."}
    payload = {"claim_id": claim_id, "reason": (reason or "").strip()}
    verb = "Approve" if action == "approve_comp_off_claim" else "Reject"
    preview_text = (
        f"### {verb} Comp-Off Claim Preview (Confirmation Required)\n"
        f"- **Claim:** {claim_id} ({c.work_date.isoformat()}, {c.hours_worked:g}h → {c.calculated_entitlement:g} day(s))\n"
        + (f"- **Reason:** {payload['reason']}\n" if payload["reason"] else "")
        + "\nReply **Confirm** to proceed, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type=action, payload=payload, preview_text=preview_text
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": action, "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def decide_comp_off_tx(
    actor_id: str, *, action: str, claim_id: str, reason: str = "", confirmation_id: Optional[str] = None
) -> Dict[str, Any]:
    payload = {"claim_id": claim_id, "reason": (reason or "").strip()}
    check = await _consume_confirmation(actor_id, action, confirmation_id, payload)
    if not check.get("ok"):
        return check
    res = await decide_comp_off_claim(
        actor_id, claim_id=claim_id,
        decision="approve" if action == "approve_comp_off_claim" else "reject",
        reason=payload["reason"],
    )
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to process Comp-off decision.")}


async def prepare_comp_off_cancel(
    actor_id: str, *, claim_id: Optional[str], reason: str = "", thread_id: Optional[str] = None
) -> Dict[str, Any]:
    if not claim_id:
        return {"ok": False, "error": "Please specify the Comp-off claim ID (e.g., CO-27001)."}
    async with get_session() as session:
        c = await session.get(CompOffClaim, claim_id)
        if not c:
            return {"ok": False, "error": f"Comp-off claim '{claim_id}' not found."}
        if c.status != "pending":
            return {"ok": False, "error": f"Only pending claims can be cancelled (status: {c.status})."}
    payload = {"claim_id": claim_id, "reason": (reason or "").strip()}
    preview_text = (
        "### Cancel Comp-Off Claim Preview (Confirmation Required)\n"
        f"- **Claim:** {claim_id} ({c.work_date.isoformat()})\n"
        "\nReply **Confirm** to withdraw this claim, or **Cancel** to keep it."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type="cancel_comp_off_claim", payload=payload, preview_text=preview_text
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "cancel_comp_off_claim", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def cancel_comp_off_tx(
    actor_id: str, *, claim_id: str, reason: str = "", confirmation_id: Optional[str] = None
) -> Dict[str, Any]:
    payload = {"claim_id": claim_id, "reason": (reason or "").strip()}
    check = await _consume_confirmation(actor_id, "cancel_comp_off_claim", confirmation_id, payload)
    if not check.get("ok"):
        return check
    res = await cancel_comp_off_claim(actor_id, claim_id=claim_id, reason=payload["reason"])
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to cancel Comp-off claim.")}
