"""Common reimbursement foundation & Learning Allowance service (Phase 3A).

Phase 3A implements Learning Allowance (HR-06 §6.4, §6.5, §6.9; HR-07 §7.5).
Phase 3B will reuse `reimbursement_claims` and `reimbursement_attachments` for Internet Allowance.

Financial precision:
- ALL money calculations use integer paise (1 INR = 100 paise). Zero floating-point math.
- Annual learning allowance entitlement = 1,200,000 paise (INR 12,000) per calendar year.
- Unused annual allowance expires December 31 (computed dynamically per calendar year).

Design adaptation (requires user approval for HR-06 v1.1 / HR-11 v1.2 PDF updates):
- Because IntelliHR has 4 roles (no Finance role), HR Admin serves as the final
  reimbursement reviewer. Final status is "approved" (displayed as "Reimbursement Approved",
  NOT "Paid").
- Prior course approval hierarchy:
    employee -> assigned manager
    manager  -> assigned dept_hr
    dept_hr  -> hr_admin
    hr_admin -> another independently active hr_admin (no self-approval)
"""
from __future__ import annotations

import hashlib
import os
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.timeutil import parse_date, reference_today
from db.leave_workflow_service import create_pending_confirmation
from db.mcp_admin_service import _consume_confirmation, _finalize_confirmation
from db.models import (
    AuditLog,
    Department,
    LearningApprovalRequest,
    Notification,
    ReimbursementAttachment,
    ReimbursementClaim,
    User,
)
from db.session import get_session

ANNUAL_LEARNING_ENTITLEMENT_PAISE = 12_000 * 100  # INR 12,000
EXPENSE_CLAIM_DEADLINE_CALENDAR_DAYS = 10         # HR-06 §6.5
MAX_RECEIPT_BYTES = 5 * 1024 * 1024               # 5 MB
RECEIPTS_DIR = Path(os.getenv("RECEIPTS_DIR", "/app/intellihr_data/receipts"))

_MAGIC_SIGNATURES = (
    (b"%PDF-", "application/pdf", ".pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def inr_to_paise(value: Any) -> int:
    """Parse INR amount strictly using Decimal into integer paise."""
    if value is None or str(value).strip() == "":
        raise ValueError("Amount is required.")
    clean = re.sub(r"[₹,\s]|INR", "", str(value), flags=re.IGNORECASE).strip()
    try:
        dec = Decimal(clean)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid amount '{value}'.") from exc
    if dec <= 0:
        raise ValueError("Amount must be greater than zero.")
    return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def paise_to_inr(paise: Optional[int]) -> Optional[str]:
    if paise is None:
        return None
    val = Decimal(int(paise)) / Decimal(100)
    return f"{val:.2f}"


def detect_safe_receipt_type(content: bytes) -> Tuple[str, str]:
    """Validate actual file magic bytes (PDF/PNG/JPEG only). Raises ValueError otherwise."""
    if not content:
        raise ValueError("Receipt file is empty.")
    if len(content) > MAX_RECEIPT_BYTES:
        raise ValueError("Receipt file exceeds the 5 MB limit.")
    for sig, mime, ext in _MAGIC_SIGNATURES:
        if content.startswith(sig):
            return mime, ext
    raise ValueError("Unsupported file type. Only valid PDF, PNG, and JPG/JPEG receipts are allowed.")


def _ensure_receipts_dir() -> Path:
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
    return RECEIPTS_DIR


async def _next_id(session: AsyncSession, col, prefix: str, year: int) -> str:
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


async def _find_independent_hr_admin(session: AsyncSession, *, exclude_user_id: Optional[str] = None) -> Optional[User]:
    q = select(User).where(User.role == "hr_admin", User.is_active.is_(True))
    if exclude_user_id:
        q = q.where(User.id != exclude_user_id)
    rows = (await session.execute(q.order_by(User.created_at.asc()))).scalars().all()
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


def _is_learning_eligible(emp: User) -> Tuple[bool, Optional[str]]:
    if not emp.is_active or emp.employment_status == "inactive":
        return False, "Employee account is inactive."
    if emp.employment_status == "pending_onboarding":
        return False, "Employee HR onboarding is pending; eligibility cannot be verified."
    if emp.employment_type != "permanent":
        return False, f"Only permanent employees are eligible for the annual learning allowance (current type: '{emp.employment_type}', HR-06 §6.4)."
    if emp.employment_status not in ("confirmed", "not_applicable") or emp.probation_status not in ("completed", "not_applicable"):
        return False, f"Employees on probation or unconfirmed status ('{emp.employment_status}' / '{emp.probation_status}') are not eligible for the learning allowance (HR-06 §6.4)."
    return True, None


def _serialize_lrn(r: LearningApprovalRequest, umap: Dict[str, User]) -> Dict[str, Any]:
    emp = umap.get(r.employee_id)
    rev = umap.get(r.reviewer_id) if r.reviewer_id else None
    dec = umap.get(r.decided_by) if r.decided_by else None
    return {
        "request_id": r.request_id,
        "request_kind": "learning_approval",
        "employee_id": r.employee_id,
        "employee_name": emp.name if emp else r.employee_id,
        "department": emp.department if emp else None,
        "course_name": r.course_name,
        "provider": r.provider or "",
        "purpose": r.purpose or "",
        "estimated_amount": paise_to_inr(r.estimated_amount_paise),
        "estimated_amount_paise": r.estimated_amount_paise,
        "approved_amount": paise_to_inr(r.approved_amount_paise),
        "approved_amount_paise": r.approved_amount_paise,
        "allowance_year": r.allowance_year,
        "expected_purchase_date": r.expected_purchase_date.isoformat() if r.expected_purchase_date else None,
        "status": r.status,
        "approval_stage": r.approval_stage,
        "reviewer_id": r.reviewer_id,
        "reviewer_name": rev.name if rev else None,
        "decided_by": r.decided_by,
        "decided_by_name": dec.name if dec else None,
        "decided_at": r.decided_at.isoformat() if r.decided_at else None,
        "rejection_reason": r.rejection_reason,
        "cancellation_reason": r.cancellation_reason,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _serialize_claim(c: ReimbursementClaim, umap: Dict[str, User]) -> Dict[str, Any]:
    emp = umap.get(c.employee_id)
    rev = umap.get(c.reviewer_id) if c.reviewer_id else None
    dec = umap.get(c.decided_by) if c.decided_by else None
    return {
        "claim_id": c.claim_id,
        "request_kind": "reimbursement_claim",
        "employee_id": c.employee_id,
        "employee_name": emp.name if emp else c.employee_id,
        "department": emp.department if emp else None,
        "category": c.category,
        "learning_approval_id": c.learning_approval_id,
        "claimed_amount": paise_to_inr(c.claimed_amount_paise),
        "claimed_amount_paise": c.claimed_amount_paise,
        "approved_amount": paise_to_inr(c.approved_amount_paise),
        "approved_amount_paise": c.approved_amount_paise,
        "expense_date": c.expense_date.isoformat(),
        "allowance_period": c.allowance_period,
        "receipt_number": c.receipt_number or "",
        "attachment_id": c.attachment_id,
        "description": c.description or "",
        "status": c.status,
        "status_label": "Reimbursement Approved" if c.status == "approved" else c.status.title(),
        "reviewer_id": c.reviewer_id,
        "reviewer_name": rev.name if rev else None,
        "decided_by": c.decided_by,
        "decided_by_name": dec.name if dec else None,
        "decided_at": c.decided_at.isoformat() if c.decided_at else None,
        "rejection_reason": c.rejection_reason,
        "cancellation_reason": c.cancellation_reason,
        "submitted_date": c.submitted_date.isoformat() if c.submitted_date else None,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


# --------------------------------------------------------------------------
# 1. Learning Allowance Balance (Computed live in integer paise)
# --------------------------------------------------------------------------


async def _compute_learning_balance_in_session(
    session: AsyncSession, emp: User, year: int
) -> Dict[str, Any]:
    eligible, reason = _is_learning_eligible(emp)
    entitlement = ANNUAL_LEARNING_ENTITLEMENT_PAISE if eligible else 0

    # Active reservations: approved courses (not yet fulfilled, cancelled, rejected, or expired)
    lrn_rows = (
        await session.execute(
            select(LearningApprovalRequest).where(
                LearningApprovalRequest.employee_id == emp.employee_id,
                LearningApprovalRequest.allowance_year == year,
                LearningApprovalRequest.status == "approved",
            )
        )
    ).scalars().all()
    reserved_paise = sum(int(r.approved_amount_paise or r.estimated_amount_paise or 0) for r in lrn_rows)

    # Utilized: approved learning reimbursement claims for this calendar year
    clm_rows = (
        await session.execute(
            select(ReimbursementClaim).where(
                ReimbursementClaim.employee_id == emp.employee_id,
                ReimbursementClaim.category == "learning",
                ReimbursementClaim.allowance_period == str(year),
                ReimbursementClaim.status == "approved",
            )
        )
    ).scalars().all()
    utilized_paise = sum(int(c.approved_amount_paise or c.claimed_amount_paise or 0) for c in clm_rows)

    available_paise = max(0, entitlement - reserved_paise - utilized_paise)
    return {
        "category": "learning",
        "allowance_year": year,
        "employee_id": emp.employee_id,
        "employee_name": emp.name,
        "eligible": eligible,
        "ineligible_reason": reason,
        "annual_entitlement": paise_to_inr(entitlement),
        "annual_entitlement_paise": entitlement,
        "reserved_amount": paise_to_inr(reserved_paise),
        "reserved_amount_paise": reserved_paise,
        "utilized_amount": paise_to_inr(utilized_paise),
        "utilized_amount_paise": utilized_paise,
        "available_amount": paise_to_inr(available_paise),
        "available_amount_paise": available_paise,
        "expiry_rule": f"Unused {year} learning allowance expires on {year}-12-31 (no carry-forward, HR-06 §6.4).",
    }


async def get_allowance_balance(
    actor_id: str, *, category: str = "learning", year: Optional[int] = None, target_employee: Optional[str] = None
) -> Dict[str, Any]:
    cat = (category or "learning").strip().lower()
    if cat != "learning":
        return {"error": f"Allowance category '{category}' is not enabled yet. Only 'learning' is supported in Phase 3A."}
    yr = int(year or reference_today().year)
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}
        target = actor
        if target_employee and target_employee.strip().lower() not in ("me", "myself", "self", actor.employee_id.lower(), actor.name.lower()):
            if actor.role != "hr_admin":
                return {"unauthorized": True, "error": "Only HR Admin can view another employee's financial allowance balance."}
            from db.user_repository import resolve_user
            m, _ = await resolve_user(session, target_employee, actor)
            if not m:
                return {"error": f"Employee '{target_employee}' not found."}
            target = m
        return await _compute_learning_balance_in_session(session, target, yr)


# --------------------------------------------------------------------------
# 2. Private Receipt Attachments (No OCR, no RAG, no JWT in URLs)
# --------------------------------------------------------------------------


async def save_receipt_attachment(
    actor_id: str, *, original_filename: str, content: bytes
) -> Dict[str, Any]:
    try:
        mime, ext = detect_safe_receipt_type(content)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}

        att_id = f"RCP-{uuid.uuid4().hex[:8].upper()}"
        safe_name = f"{att_id}{ext}"
        digest = hashlib.sha256(content).hexdigest()

        dest_dir = _ensure_receipts_dir()
        dest_path = (dest_dir / safe_name).resolve()
        if not str(dest_path).startswith(str(dest_dir.resolve())):
            return {"ok": False, "error": "Invalid file path."}
        dest_path.write_bytes(content)

        disp_name = Path(original_filename or f"receipt{ext}").name[:120]
        row = ReimbursementAttachment(
            attachment_id=att_id,
            owner_user_id=actor.id,
            owner_employee_id=actor.employee_id,
            safe_filename=safe_name,
            original_filename=disp_name,
            mime_type=mime,
            file_size=len(content),
            sha256=digest,
        )
        session.add(row)
        await session.flush()
        return {
            "ok": True,
            "attachment": {
                "attachment_id": att_id,
                "original_filename": disp_name,
                "mime_type": mime,
                "file_size": len(content),
            },
        }


async def read_receipt_attachment(actor_id: str, attachment_id: str) -> Dict[str, Any]:
    """Only receipt owner and HR Admin reimbursement reviewers may view private receipts."""
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"unauthorized": True, "error": "Unauthorized."}
        att = await session.get(ReimbursementAttachment, attachment_id)
        if not att:
            return {"not_found": True, "error": "Receipt attachment not found."}
        if att.owner_user_id != actor.id and actor.role != "hr_admin":
            return {"unauthorized": True, "error": "Private receipts are accessible only to the owner and authorized HR Admin reviewers."}

        dest_dir = _ensure_receipts_dir().resolve()
        fpath = (dest_dir / Path(att.safe_filename).name).resolve()
        if not str(fpath).startswith(str(dest_dir)) or not fpath.exists():
            return {"not_found": True, "error": "Receipt file not found on storage."}
        return {
            "ok": True,
            "content": fpath.read_bytes(),
            "mime_type": att.mime_type,
            "filename": att.original_filename,
        }


# --------------------------------------------------------------------------
# 3. Prior Learning Course Approval Workflow
# --------------------------------------------------------------------------


async def submit_learning_approval(
    actor_id: str,
    *,
    course_name: str,
    provider: str = "",
    purpose: str = "",
    estimated_amount: Any,
    allowance_year: Optional[int] = None,
    expected_purchase_date: Optional[date] = None,
) -> Dict[str, Any]:
    cname = (course_name or "").strip()
    purp = (purpose or "").strip()
    if not cname:
        return {"ok": False, "error": "Course or certification name is required."}
    if not purp:
        return {"ok": False, "error": "A brief professional learning purpose is required."}
    try:
        est_paise = inr_to_paise(estimated_amount)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    yr = int(allowance_year or (expected_purchase_date.year if expected_purchase_date else reference_today().year))

    async with get_session() as session:
        emp = (await session.execute(select(User).where(User.id == actor_id).with_for_update())).scalar_one_or_none()
        if not emp or not emp.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        ok_el, err_el = _is_learning_eligible(emp)
        if not ok_el:
            return {"ok": False, "error": err_el}

        bal = await _compute_learning_balance_in_session(session, emp, yr)
        if est_paise > bal["available_amount_paise"]:
            return {
                "ok": False,
                "error": (
                    f"Estimated cost INR {paise_to_inr(est_paise)} exceeds your available {yr} learning allowance "
                    f"of INR {bal['available_amount']} (entitlement INR {bal['annual_entitlement']}, "
                    f"reserved INR {bal['reserved_amount']}, utilized INR {bal['utilized_amount']})."
                ),
            }

        # Determine prior course approver (no self-approval for any role, including HR Admin!)
        if emp.role == "employee":
            if not emp.manager_id:
                return {"ok": False, "error": "No reporting manager assigned to your account."}
            rev = (await session.execute(select(User).where(User.employee_id == emp.manager_id, User.is_active.is_(True)))).scalar_one_or_none()
            stage = "pending_manager"
        elif emp.role == "manager":
            rev = await _find_dept_hr(session, emp.department_id)
            stage = "pending_dept_hr"
        elif emp.role == "dept_hr":
            rev = await _find_independent_hr_admin(session, exclude_user_id=emp.id)
            stage = "pending_hr_admin"
        else:
            rev = await _find_independent_hr_admin(session, exclude_user_id=emp.id)
            stage = "pending_hr_admin"
            if not rev:
                return {
                    "ok": False,
                    "error": (
                        "Self-approval is not allowed for learning allowance requests. "
                        "No second active HR Admin is available for independent authorization."
                    ),
                }

        if not rev:
            return {"ok": False, "error": "No active authorized reviewer found for your course approval request."}

        rid = await _next_id(session, LearningApprovalRequest.request_id, "LRN", yr)
        row = LearningApprovalRequest(
            request_id=rid, employee_id=emp.employee_id, applicant_role=emp.role,
            department_id=emp.department_id, course_name=cname, provider=(provider or "").strip(),
            purpose=purp, estimated_amount_paise=est_paise, allowance_year=yr,
            expected_purchase_date=expected_purchase_date,
            status="pending", approval_stage=stage, reviewer_id=rev.employee_id,
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)

        _notify(
            session, rev.id, "learning_submitted",
            f"Course approval {rid} from {emp.name}",
            f"{emp.name} requested approval for '{cname}' (INR {paise_to_inr(est_paise)}, {yr}).",
            rid, f"lrn_sub:{rid}:{rev.id}",
        )
        _audit(
            session, actor_user_id=emp.id, target_user_id=emp.id, department_id=emp.department_id,
            entity_type="learning_approval", entity_id=rid, action="learning_approval_submitted",
            changes={"course": cname, "estimated_inr": paise_to_inr(est_paise), "year": yr},
        )
        return {"ok": True, "request": _serialize_lrn(row, {emp.employee_id: emp, rev.employee_id: rev})}


async def decide_learning_approval(
    actor_id: str, *, request_id: str, decision: str, reason: str = ""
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
        row = (
            await session.execute(select(LearningApprovalRequest).where(LearningApprovalRequest.request_id == request_id).with_for_update())
        ).scalar_one_or_none()
        if not row:
            return {"ok": False, "error": f"Course approval request '{request_id}' not found."}
        if row.status != "pending":
            return {"ok": False, "error": f"Course approval request '{request_id}' is already {row.status}."}
        if row.employee_id == actor.employee_id:
            return {"ok": False, "unauthorized": True, "error": "You cannot approve or reject your own course request."}

        stage = row.approval_stage
        ok_auth = (
            (stage == "pending_manager" and actor.role == "manager" and row.reviewer_id == actor.employee_id)
            or (stage == "pending_dept_hr" and actor.role == "dept_hr" and row.department_id in await _dept_hr_dept_ids(session, actor))
            or (stage == "pending_hr_admin" and actor.role == "hr_admin")
        )
        if not ok_auth:
            return {"ok": False, "unauthorized": True, "error": f"Not authorized to {dec} '{request_id}' at stage '{stage}'."}

        emp = (await session.execute(select(User).where(User.employee_id == row.employee_id).with_for_update())).scalar_one_or_none()
        if not emp:
            return {"ok": False, "error": "Applicant record not found."}
        now = _utc_now()

        if dec == "reject":
            row.status = "rejected"
            row.approval_stage = "rejected"
            row.decided_by = actor.employee_id
            row.decided_at = now
            row.rejection_reason = reason.strip()
            await session.flush()
            await session.refresh(row)
            _notify(
                session, emp.id, "learning_rejected",
                f"Course request {row.request_id} rejected",
                f"Your request for '{row.course_name}' was rejected by {actor.name}. Reason: {row.rejection_reason}",
                row.request_id, f"lrn_rej:{row.request_id}:{actor.id}",
            )
            _audit(
                session, actor_user_id=actor.id, target_user_id=emp.id, department_id=row.department_id,
                entity_type="learning_approval", entity_id=row.request_id, action="learning_approval_rejected",
                changes={"reason": row.rejection_reason},
            )
            umap = await _users_by_eids(session, {row.employee_id, row.reviewer_id, row.decided_by})
            return {"ok": True, "request": _serialize_lrn(row, umap)}

        # Row-locked revalidation of annual balance before reserving!
        bal = await _compute_learning_balance_in_session(session, emp, row.allowance_year)
        if row.estimated_amount_paise > bal["available_amount_paise"]:
            return {
                "ok": False,
                "error": (
                    f"Cannot approve: INR {paise_to_inr(row.estimated_amount_paise)} exceeds remaining "
                    f"{row.allowance_year} allowance of INR {bal['available_amount']}."
                ),
            }

        row.status = "approved"
        row.approval_stage = "completed"
        row.approved_amount_paise = row.estimated_amount_paise
        row.decided_by = actor.employee_id
        row.decided_at = now
        await session.flush()
        await session.refresh(row)

        _notify(
            session, emp.id, "learning_approved",
            f"Course request {row.request_id} approved",
            f"'{row.course_name}' approved! INR {paise_to_inr(row.approved_amount_paise)} reserved from your {row.allowance_year} learning allowance. Upload receipt after purchase to claim reimbursement.",
            row.request_id, f"lrn_app:{row.request_id}:{actor.id}",
        )
        _audit(
            session, actor_user_id=actor.id, target_user_id=emp.id, department_id=row.department_id,
            entity_type="learning_approval", entity_id=row.request_id, action="learning_approval_approved",
            changes={"reserved_inr": paise_to_inr(row.approved_amount_paise), "year": row.allowance_year},
        )
        umap = await _users_by_eids(session, {row.employee_id, row.reviewer_id, row.decided_by})
        return {"ok": True, "request": _serialize_lrn(row, umap)}


async def cancel_learning_approval(actor_id: str, *, request_id: str, reason: str = "") -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        row = (
            await session.execute(select(LearningApprovalRequest).where(LearningApprovalRequest.request_id == request_id).with_for_update())
        ).scalar_one_or_none()
        if not actor or not row:
            return {"ok": False, "error": f"Course approval request '{request_id}' not found."}
        if row.employee_id != actor.employee_id and actor.role != "hr_admin":
            return {"ok": False, "unauthorized": True, "error": "You can only cancel your own course approval request."}
        if row.status not in ("pending", "approved"):
            return {"ok": False, "error": f"Cannot cancel request in status '{row.status}'."}

        # Ensure no pending or approved reimbursement claim depends on this course approval
        active_claim = (
            await session.execute(
                select(ReimbursementClaim).where(
                    ReimbursementClaim.learning_approval_id == row.request_id,
                    ReimbursementClaim.status.in_(("pending", "approved")),
                )
            )
        ).scalar_one_or_none()
        if active_claim:
            return {"ok": False, "error": f"Cannot cancel '{request_id}' while reimbursement claim '{active_claim.claim_id}' is {active_claim.status}."}

        prev_status = row.status
        row.status = "cancelled"
        row.approval_stage = "cancelled"
        row.cancellation_reason = (reason or "").strip() or "Cancelled by employee."
        await session.flush()
        await session.refresh(row)

        if prev_status == "approved" and row.reviewer_id and row.reviewer_id != actor.employee_id:
            rev = (await session.execute(select(User).where(User.employee_id == row.reviewer_id))).scalar_one_or_none()
            if rev:
                _notify(
                    session, rev.id, "learning_cancelled",
                    f"Course request {row.request_id} cancelled",
                    f"{actor.name} cancelled approved course '{row.course_name}'; reservation released.",
                    row.request_id, f"lrn_can:{row.request_id}:{rev.id}",
                )
        _audit(
            session, actor_user_id=actor.id, target_user_id=actor.id, department_id=row.department_id,
            entity_type="learning_approval", entity_id=row.request_id, action="learning_approval_cancelled",
            changes={"prev_status": prev_status, "reason": row.cancellation_reason},
        )
        umap = await _users_by_eids(session, {row.employee_id, row.reviewer_id})
        return {"ok": True, "request": _serialize_lrn(row, umap)}


# --------------------------------------------------------------------------
# 4. Reimbursement Claim Workflow (HR Admin final reviewer)
# --------------------------------------------------------------------------


async def submit_reimbursement_claim(
    actor_id: str,
    *,
    category: str = "learning",
    learning_approval_id: str,
    claimed_amount: Any,
    expense_date: date,
    attachment_id: str,
    receipt_number: str = "",
    description: str = "",
) -> Dict[str, Any]:
    if (category or "").strip().lower() != "learning":
        return {"ok": False, "error": "Only 'learning' reimbursement is enabled in Phase 3A."}
    try:
        amt_paise = inr_to_paise(claimed_amount)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    async with get_session() as session:
        emp = (await session.execute(select(User).where(User.id == actor_id).with_for_update())).scalar_one_or_none()
        if not emp or not emp.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}

        lrn = (
            await session.execute(select(LearningApprovalRequest).where(LearningApprovalRequest.request_id == learning_approval_id).with_for_update())
        ).scalar_one_or_none()
        if not lrn:
            return {"ok": False, "error": f"Course approval '{learning_approval_id}' not found."}
        if lrn.employee_id != emp.employee_id:
            return {"ok": False, "unauthorized": True, "error": "Course approval does not belong to you."}
        if lrn.status != "approved":
            return {"ok": False, "error": f"Course approval '{learning_approval_id}' must be approved and unused (status: {lrn.status})."}

        # Verify receipt attachment
        att = (
            await session.execute(select(ReimbursementAttachment).where(ReimbursementAttachment.attachment_id == attachment_id).with_for_update())
        ).scalar_one_or_none()
        if not att:
            return {"ok": False, "error": f"Receipt attachment '{attachment_id}' not found. Upload your receipt first in Allowances & Reimbursements."}
        if att.owner_user_id != emp.id:
            return {"ok": False, "unauthorized": True, "error": "Receipt attachment does not belong to you."}
        if att.claim_id is not None:
            return {"ok": False, "error": f"Receipt '{attachment_id}' has already been submitted for claim '{att.claim_id}'."}

        # Duplicate active/approved claim check on same course
        dup_claim = (
            await session.execute(
                select(ReimbursementClaim).where(
                    ReimbursementClaim.learning_approval_id == lrn.request_id,
                    ReimbursementClaim.status.in_(("pending", "approved")),
                )
            )
        ).scalar_one_or_none()
        if dup_claim:
            return {"ok": False, "error": f"An active or approved claim ({dup_claim.claim_id}, {dup_claim.status}) already exists for '{lrn.request_id}'."}

        # Purchase date must occur on/after approval date and within 10 calendar days of submission (HR-06 §6.5)
        today = reference_today()
        approved_on = lrn.decided_at.date() if lrn.decided_at else lrn.created_at.date()
        if expense_date < approved_on:
            return {"ok": False, "error": f"Purchase date ({expense_date.isoformat()}) precedes prior course approval ({approved_on.isoformat()})."}
        if (today - expense_date).days > EXPENSE_CLAIM_DEADLINE_CALENDAR_DAYS:
            return {"ok": False, "error": f"Expense submission deadline exceeded ({EXPENSE_CLAIM_DEADLINE_CALENDAR_DAYS} calendar days from purchase per HR-06 §6.5)."}

        approved_cap = int(lrn.approved_amount_paise or lrn.estimated_amount_paise)
        if amt_paise > approved_cap:
            return {
                "ok": False,
                "error": (
                    f"Claimed amount INR {paise_to_inr(amt_paise)} exceeds the approved reservation of "
                    f"INR {paise_to_inr(approved_cap)}. Excess costs require revised approval."
                ),
            }

        # Final reimbursement reviewer: HR Admin (independent if applicant is HR Admin)
        rev = await _find_independent_hr_admin(session, exclude_user_id=emp.id)
        if not rev:
            return {"ok": False, "error": "No independent active HR Admin reviewer is available for reimbursement approval."}

        cid = await _next_id(session, ReimbursementClaim.claim_id, "RMB", lrn.allowance_year)
        claim = ReimbursementClaim(
            claim_id=cid, employee_id=emp.employee_id, applicant_role=emp.role,
            department_id=emp.department_id, category="learning",
            learning_approval_id=lrn.request_id, claimed_amount_paise=amt_paise,
            expense_date=expense_date, allowance_period=str(lrn.allowance_year),
            receipt_number=(receipt_number or "").strip(), attachment_id=att.attachment_id,
            description=(description or "").strip() or f"Reimbursement for {lrn.course_name}",
            status="pending", reviewer_id=rev.employee_id, submitted_date=today,
        )
        session.add(claim)
        att.claim_id = cid
        await session.flush()
        await session.refresh(claim)

        _notify(
            session, rev.id, "reimbursement_submitted",
            f"Reimbursement claim {cid} from {emp.name}",
            f"{emp.name} submitted learning reimbursement for '{lrn.course_name}' (INR {paise_to_inr(amt_paise)}, ref {lrn.request_id}).",
            cid, f"rmb_sub:{cid}:{rev.id}",
        )
        _audit(
            session, actor_user_id=emp.id, target_user_id=emp.id, department_id=emp.department_id,
            entity_type="reimbursement_claim", entity_id=cid, action="reimbursement_submitted",
            changes={"category": "learning", "course_ref": lrn.request_id, "claimed_inr": paise_to_inr(amt_paise)},
        )
        return {"ok": True, "claim": _serialize_claim(claim, {emp.employee_id: emp, rev.employee_id: rev})}


async def decide_reimbursement_claim(
    actor_id: str, *, claim_id: str, decision: str, reason: str = ""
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
        if actor.role != "hr_admin":
            return {"ok": False, "unauthorized": True, "error": "Only HR Admin can approve or reject final reimbursement claims."}

        claim = (
            await session.execute(select(ReimbursementClaim).where(ReimbursementClaim.claim_id == claim_id).with_for_update())
        ).scalar_one_or_none()
        if not claim:
            return {"ok": False, "error": f"Reimbursement claim '{claim_id}' not found."}
        if claim.status != "pending":
            return {"ok": False, "error": f"Reimbursement claim '{claim_id}' is already {claim.status}."}
        if claim.employee_id == actor.employee_id:
            return {"ok": False, "unauthorized": True, "error": "Self-approval of reimbursement claims is prohibited."}

        emp = (await session.execute(select(User).where(User.employee_id == claim.employee_id))).scalar_one_or_none()
        lrn = (
            await session.execute(
                select(LearningApprovalRequest)
                .where(LearningApprovalRequest.request_id == claim.learning_approval_id)
                .with_for_update()
            )
        ).scalar_one_or_none() if claim.learning_approval_id else None
        now = _utc_now()

        if dec == "reject":
            claim.status = "rejected"
            claim.decided_by = actor.employee_id
            claim.decided_at = now
            claim.rejection_reason = reason.strip()
            # Release attachment lock so employee can upload corrected receipt or resubmit
            if claim.attachment_id:
                att = await session.get(ReimbursementAttachment, claim.attachment_id)
                if att and att.claim_id == claim.claim_id:
                    att.claim_id = None
            await session.flush()
            await session.refresh(claim)
            if emp:
                _notify(
                    session, emp.id, "reimbursement_rejected",
                    f"Reimbursement {claim.claim_id} rejected",
                    f"Your learning reimbursement claim (INR {paise_to_inr(claim.claimed_amount_paise)}) was rejected by {actor.name}. Reason: {claim.rejection_reason}. You may resubmit against {claim.learning_approval_id}.",
                    claim.claim_id, f"rmb_rej:{claim.claim_id}:{actor.id}",
                )
            _audit(
                session, actor_user_id=actor.id, target_user_id=emp.id if emp else None, department_id=claim.department_id,
                entity_type="reimbursement_claim", entity_id=claim.claim_id, action="reimbursement_rejected",
                changes={"reason": claim.rejection_reason},
            )
            umap = await _users_by_eids(session, {claim.employee_id, claim.reviewer_id, claim.decided_by})
            return {"ok": True, "claim": _serialize_claim(claim, umap)}

        # Approve: fulfill course approval (releases unused reservation delta atomically!)
        if not lrn or lrn.status != "approved":
            return {"ok": False, "error": "Associated course approval is no longer open for reimbursement."}
        claim.status = "approved"
        claim.approved_amount_paise = claim.claimed_amount_paise
        claim.decided_by = actor.employee_id
        claim.decided_at = now
        lrn.status = "fulfilled"
        released_paise = max(0, int(lrn.approved_amount_paise or lrn.estimated_amount_paise) - int(claim.approved_amount_paise))

        await session.flush()
        await session.refresh(claim)
        if emp:
            _notify(
                session, emp.id, "reimbursement_approved",
                f"Reimbursement Approved: {claim.claim_id}",
                f"Approved INR {paise_to_inr(claim.approved_amount_paise)} for {lrn.course_name} ({claim.allowance_period})."
                + (f" Unused reservation of INR {paise_to_inr(released_paise)} released." if released_paise else "")
                + " Note: status is Reimbursement Approved (not Paid).",
                claim.claim_id, f"rmb_app:{claim.claim_id}:{actor.id}",
            )
        _audit(
            session, actor_user_id=actor.id, target_user_id=emp.id if emp else None, department_id=claim.department_id,
            entity_type="reimbursement_claim", entity_id=claim.claim_id, action="reimbursement_approved",
            changes={"approved_inr": paise_to_inr(claim.approved_amount_paise), "released_inr": paise_to_inr(released_paise)},
        )
        umap = await _users_by_eids(session, {claim.employee_id, claim.reviewer_id, claim.decided_by})
        return {"ok": True, "claim": _serialize_claim(claim, umap), "released_unused_inr": paise_to_inr(released_paise)}


async def cancel_reimbursement_claim(actor_id: str, *, claim_id: str, reason: str = "") -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        claim = (
            await session.execute(select(ReimbursementClaim).where(ReimbursementClaim.claim_id == claim_id).with_for_update())
        ).scalar_one_or_none()
        if not actor or not claim:
            return {"ok": False, "error": f"Reimbursement claim '{claim_id}' not found."}
        if claim.employee_id != actor.employee_id and actor.role != "hr_admin":
            return {"ok": False, "unauthorized": True, "error": "You can only cancel your own pending reimbursement claim."}
        if claim.status != "pending":
            return {"ok": False, "error": f"Only pending reimbursement claims can be withdrawn (status: {claim.status})."}
        claim.status = "cancelled"
        claim.cancellation_reason = (reason or "").strip() or "Withdrawn by employee."
        if claim.attachment_id:
            att = await session.get(ReimbursementAttachment, claim.attachment_id)
            if att and att.claim_id == claim.claim_id:
                att.claim_id = None
        await session.flush()
        await session.refresh(claim)
        _audit(
            session, actor_user_id=actor.id, target_user_id=actor.id, department_id=claim.department_id,
            entity_type="reimbursement_claim", entity_id=claim.claim_id, action="reimbursement_cancelled",
            changes={"reason": claim.cancellation_reason},
        )
        umap = await _users_by_eids(session, {claim.employee_id, claim.reviewer_id})
        return {"ok": True, "claim": _serialize_claim(claim, umap)}


async def get_reimbursement_requests(
    actor_id: str,
    *,
    scope: str = "mine",  # mine | approvals | all
    status: Optional[str] = None,
    year: Optional[int] = None,
) -> Dict[str, Any]:
    async with get_session() as session:
        actor = await session.get(User, actor_id)
        if not actor or not actor.is_active:
            return {"error": "Authenticated user not found or inactive."}
        sc = (scope or "mine").strip().lower()
        q_lrn = select(LearningApprovalRequest)
        q_clm = select(ReimbursementClaim)

        if sc == "mine":
            q_lrn = q_lrn.where(LearningApprovalRequest.employee_id == actor.employee_id)
            q_clm = q_clm.where(ReimbursementClaim.employee_id == actor.employee_id)
        elif sc == "approvals":
            if actor.role == "employee":
                return {"unauthorized": True, "error": "Employees do not have an approval queue."}
            if actor.role == "manager":
                q_lrn = q_lrn.where(LearningApprovalRequest.status == "pending", LearningApprovalRequest.approval_stage == "pending_manager", LearningApprovalRequest.reviewer_id == actor.employee_id)
                q_clm = q_clm.where(False)
            elif actor.role == "dept_hr":
                dids = await _dept_hr_dept_ids(session, actor)
                q_lrn = q_lrn.where(LearningApprovalRequest.status == "pending", LearningApprovalRequest.approval_stage == "pending_dept_hr", LearningApprovalRequest.department_id.in_(dids) if dids else False)
                q_clm = q_clm.where(False)
            else:  # hr_admin
                q_lrn = q_lrn.where(LearningApprovalRequest.status == "pending", LearningApprovalRequest.approval_stage == "pending_hr_admin", LearningApprovalRequest.employee_id != actor.employee_id)
                q_clm = q_clm.where(ReimbursementClaim.status == "pending", ReimbursementClaim.employee_id != actor.employee_id)
        elif sc == "all":
            if actor.role != "hr_admin":
                return {"unauthorized": True, "error": "Only HR Admin can view all reimbursement records."}
        else:
            return {"error": f"Unknown scope '{scope}'. Use mine, approvals, or all."}

        if status:
            st = status.strip().lower()
            q_lrn = q_lrn.where(LearningApprovalRequest.status == st)
            q_clm = q_clm.where(ReimbursementClaim.status == st)
        if year:
            q_lrn = q_lrn.where(LearningApprovalRequest.allowance_year == int(year))
            q_clm = q_clm.where(ReimbursementClaim.allowance_period == str(year))

        lrns = (await session.execute(q_lrn.order_by(LearningApprovalRequest.created_at.desc()).limit(100))).scalars().all()
        clms = (await session.execute(q_clm.order_by(ReimbursementClaim.created_at.desc()).limit(100))).scalars().all()
        eids = set()
        for r in lrns:
            eids.update({r.employee_id, r.reviewer_id, r.decided_by})
        for c in clms:
            eids.update({c.employee_id, c.reviewer_id, c.decided_by})
        umap = await _users_by_eids(session, eids)
        return {
            "scope": sc,
            "learning_approvals": [_serialize_lrn(r, umap) for r in lrns],
            "reimbursement_claims": [_serialize_claim(c, umap) for c in clms],
        }


# --------------------------------------------------------------------------
# 5. Confirmation-Gated MCP Prepare / Execute Wrappers
# --------------------------------------------------------------------------


async def prepare_learning_approval(
    actor_id: str,
    *,
    thread_id: Optional[str],
    course_name: Optional[str],
    provider: str = "",
    purpose: str = "",
    estimated_amount: Any = None,
    allowance_year: Optional[int] = None,
) -> Dict[str, Any]:
    cname = (course_name or "").strip()
    if not cname:
        return {"ok": False, "error": "Please specify the course or certification name."}
    if estimated_amount is None:
        return {"ok": False, "error": "Please specify the estimated cost in INR (e.g., ₹3,000)."}
    try:
        est_paise = inr_to_paise(estimated_amount)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    purp = (purpose or "").strip() or f"Professional learning: {cname}"
    yr = int(allowance_year or reference_today().year)
    async with get_session() as session:
        emp = await session.get(User, actor_id)
        if not emp or not emp.is_active:
            return {"ok": False, "error": "Authenticated user not found or inactive."}
        ok_el, err_el = _is_learning_eligible(emp)
        if not ok_el:
            return {"ok": False, "error": err_el}
        bal = await _compute_learning_balance_in_session(session, emp, yr)
        if est_paise > bal["available_amount_paise"]:
            return {"ok": False, "error": f"Estimated cost INR {paise_to_inr(est_paise)} exceeds available {yr} allowance of INR {bal['available_amount']}."}

    payload = {
        "course_name": cname, "provider": (provider or "").strip(),
        "purpose": purp, "estimated_amount_paise": est_paise, "allowance_year": yr,
    }
    preview_text = (
        "### Course Approval Preview (Confirmation Required)\n"
        f"- **Course:** {cname}\n"
        f"- **Estimated Cost:** INR {paise_to_inr(est_paise)}\n"
        f"- **Allowance Year:** {yr} (Available now: INR {bal['available_amount']})\n"
        f"- **Purpose:** {purp}\n\n"
        "No reservation is made until approved. Reply **Confirm** to submit, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type="request_learning_approval",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "request_learning_approval", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def request_learning_approval_tx(
    actor_id: str, *, course_name: str, estimated_amount: Any, provider: str = "", purpose: str = "",
    allowance_year: Optional[int] = None, confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    est_paise = inr_to_paise(estimated_amount)
    yr = int(allowance_year or reference_today().year)
    payload = {
        "course_name": (course_name or "").strip(), "provider": (provider or "").strip(),
        "purpose": (purpose or "").strip() or f"Professional learning: {(course_name or '').strip()}",
        "estimated_amount_paise": est_paise, "allowance_year": yr,
    }
    check = await _consume_confirmation(actor_id, "request_learning_approval", confirmation_id, payload)
    if not check.get("ok"):
        return check
    res = await submit_learning_approval(
        actor_id, course_name=payload["course_name"], provider=payload["provider"],
        purpose=payload["purpose"], estimated_amount=paise_to_inr(est_paise), allowance_year=yr,
    )
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to submit course approval.")}


async def prepare_submit_reimbursement(
    actor_id: str, *, thread_id: Optional[str], learning_approval_id: Optional[str],
    claimed_amount: Any, expense_date: Optional[str], attachment_id: Optional[str],
    receipt_number: str = "", description: str = "",
) -> Dict[str, Any]:
    if not learning_approval_id:
        return {"ok": False, "error": "Please specify the approved course reference (e.g., LRN-26001)."}
    if not attachment_id:
        return {"ok": False, "error": "Please upload your receipt through **Allowances & Reimbursements** first and share the receipt ID (e.g., RCP-XXXXXXXX)."}
    ed = parse_date(expense_date) if expense_date else reference_today()
    try:
        paise = inr_to_paise(claimed_amount)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    payload = {
        "learning_approval_id": learning_approval_id.strip().upper(),
        "claimed_amount_paise": paise,
        "expense_date": ed.isoformat(),
        "attachment_id": attachment_id.strip().upper(),
        "receipt_number": (receipt_number or "").strip(),
        "description": (description or "").strip(),
    }
    preview_text = (
        "### Reimbursement Claim Preview (Confirmation Required)\n"
        f"- **Course Ref:** {payload['learning_approval_id']}\n"
        f"- **Amount:** INR {paise_to_inr(paise)}\n"
        f"- **Purchase Date:** {payload['expense_date']}\n"
        f"- **Receipt ID:** {payload['attachment_id']}\n\n"
        "Note: Receipt verification is performed manually by HR Admin. Reply **Confirm** to submit."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type="submit_reimbursement",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "submit_reimbursement", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def submit_reimbursement_tx(
    actor_id: str, *, learning_approval_id: str, claimed_amount: Any, expense_date: str,
    attachment_id: str, receipt_number: str = "", description: str = "", confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    paise = inr_to_paise(claimed_amount)
    ed = parse_date(expense_date) or reference_today()
    payload = {
        "learning_approval_id": learning_approval_id.strip().upper(),
        "claimed_amount_paise": paise,
        "expense_date": ed.isoformat(),
        "attachment_id": attachment_id.strip().upper(),
        "receipt_number": (receipt_number or "").strip(),
        "description": (description or "").strip(),
    }
    check = await _consume_confirmation(actor_id, "submit_reimbursement", confirmation_id, payload)
    if not check.get("ok"):
        return check
    res = await submit_reimbursement_claim(
        actor_id, learning_approval_id=payload["learning_approval_id"],
        claimed_amount=paise_to_inr(paise), expense_date=ed, attachment_id=payload["attachment_id"],
        receipt_number=payload["receipt_number"], description=payload["description"],
    )
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to submit reimbursement.")}


async def prepare_reimbursement_decision(
    actor_id: str, *, action: str, request_id: Optional[str], reason: str = "", thread_id: Optional[str] = None
) -> Dict[str, Any]:
    if not request_id:
        return {"ok": False, "error": "Please specify the request ID (LRN-xxxxx or RMB-xxxxx)."}
    rid = request_id.strip().upper()
    kind = "learning_approval" if rid.startswith("LRN-") else "reimbursement_claim"
    if action == "reject_reimbursement" and not (reason or "").strip():
        return {"ok": False, "error": "A rejection reason is required."}
    payload = {"request_id": rid, "request_kind": kind, "reason": (reason or "").strip()}
    verb = {"approve_reimbursement": "Approve", "reject_reimbursement": "Reject", "cancel_reimbursement": "Cancel"}[action]
    preview_text = (
        f"### {verb} Preview (Confirmation Required)\n"
        f"- **Request:** {rid} (`{kind}`)\n"
        + (f"- **Reason:** {payload['reason']}\n" if payload["reason"] else "")
        + "\nReply **Confirm** to proceed, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor_id, thread_id=thread_id, action_type=action, payload=payload, preview_text=preview_text
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": action, "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def decide_reimbursement_tx(
    actor_id: str, *, action: str, request_id: str, reason: str = "", confirmation_id: Optional[str] = None
) -> Dict[str, Any]:
    rid = request_id.strip().upper()
    kind = "learning_approval" if rid.startswith("LRN-") else "reimbursement_claim"
    payload = {"request_id": rid, "request_kind": kind, "reason": (reason or "").strip()}
    check = await _consume_confirmation(actor_id, action, confirmation_id, payload)
    if not check.get("ok"):
        return check
    if action == "cancel_reimbursement":
        res = (await cancel_learning_approval(actor_id, request_id=rid, reason=payload["reason"])) if kind == "learning_approval" else (await cancel_reimbursement_claim(actor_id, claim_id=rid, reason=payload["reason"]))
    else:
        dec = "approve" if action == "approve_reimbursement" else "reject"
        res = (await decide_learning_approval(actor_id, request_id=rid, decision=dec, reason=payload["reason"])) if kind == "learning_approval" else (await decide_reimbursement_claim(actor_id, claim_id=rid, decision=dec, reason=payload["reason"]))
    await _finalize_confirmation(check["conf_id"], res, succeeded=bool(res.get("ok")))
    return res if res.get("ok") else {"error": res.get("error", "Failed to process reimbursement action.")}
