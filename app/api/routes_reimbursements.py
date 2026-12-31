"""Common reimbursement & Learning Allowance REST API (Phase 3A)."""
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.security import get_current_user
from core.timeutil import parse_date
from db import reimbursement_service as rmb_svc
from db.models import User

router = APIRouter(prefix="/reimbursements", tags=["reimbursements"])


class LearningApprovalBody(BaseModel):
    course_name: str = Field(..., min_length=2, max_length=200)
    provider: str = Field(default="", max_length=150)
    purpose: str = Field(..., min_length=3, max_length=1000)
    estimated_amount: str = Field(..., description="INR amount as decimal string, e.g. '4000.00'")
    allowance_year: Optional[int] = None
    expected_purchase_date: Optional[str] = None


class SubmitClaimBody(BaseModel):
    category: str = Field(default="learning")
    learning_approval_id: str
    claimed_amount: str = Field(..., description="INR amount as decimal string")
    expense_date: str = Field(..., description="YYYY-MM-DD")
    attachment_id: str
    receipt_number: str = Field(default="", max_length=100)
    description: str = Field(default="", max_length=1000)


class DecisionBody(BaseModel):
    reason: str = Field(default="", max_length=1000)


@router.get("/balance")
async def balance(
    category: str = Query("learning"),
    year: Optional[int] = None,
    user: User = Depends(get_current_user),
) -> dict:
    res = await rmb_svc.get_allowance_balance(user.id, category=category, year=year)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.get("/requests")
async def list_requests(
    scope: str = Query("mine", pattern="^(mine|approvals|all)$"),
    status: Optional[str] = None,
    year: Optional[int] = None,
    user: User = Depends(get_current_user),
) -> dict:
    res = await rmb_svc.get_reimbursement_requests(user.id, scope=scope, status=status, year=year)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@router.post("/learning-approvals")
async def create_learning_approval(body: LearningApprovalBody, user: User = Depends(get_current_user)) -> dict:
    try:
        exp_d = parse_date(body.expected_purchase_date) if body.expected_purchase_date else None
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    res = await rmb_svc.submit_learning_approval(
        user.id,
        course_name=body.course_name,
        provider=body.provider,
        purpose=body.purpose,
        estimated_amount=body.estimated_amount,
        allowance_year=body.allowance_year,
        expected_purchase_date=exp_d,
    )
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not submit course approval."))
    return res


@router.post("/learning-approvals/{request_id}/approve")
async def approve_learning(request_id: str, body: DecisionBody, user: User = Depends(get_current_user)) -> dict:
    res = await rmb_svc.decide_learning_approval(user.id, request_id=request_id, decision="approve", reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not approve course request."))
    return res


@router.post("/learning-approvals/{request_id}/reject")
async def reject_learning(request_id: str, body: DecisionBody, user: User = Depends(get_current_user)) -> dict:
    res = await rmb_svc.decide_learning_approval(user.id, request_id=request_id, decision="reject", reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not reject course request."))
    return res


@router.post("/learning-approvals/{request_id}/cancel")
async def cancel_learning(request_id: str, body: DecisionBody, user: User = Depends(get_current_user)) -> dict:
    res = await rmb_svc.cancel_learning_approval(user.id, request_id=request_id, reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not cancel course request."))
    return res


@router.post("/attachments")
async def upload_receipt(file: UploadFile = File(...), user: User = Depends(get_current_user)) -> dict:
    data = await file.read(rmb_svc.MAX_RECEIPT_BYTES + 1)
    res = await rmb_svc.save_receipt_attachment(user.id, original_filename=file.filename or "receipt", content=data)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not upload receipt."))
    return res


@router.get("/attachments/{attachment_id}/file")
async def view_receipt(attachment_id: str, user: User = Depends(get_current_user)) -> Response:
    res = await rmb_svc.read_receipt_attachment(user.id, attachment_id)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if res.get("not_found"):
        raise HTTPException(404, res.get("error", "Not found"))
    safe_disp = (res["filename"] or "receipt").replace('"', "_")
    return Response(
        content=res["content"],
        media_type=res["mime_type"],
        headers={"Content-Disposition": f'inline; filename="{safe_disp}"', "X-Content-Type-Options": "nosniff"},
    )


@router.post("/claims")
async def create_claim(body: SubmitClaimBody, user: User = Depends(get_current_user)) -> dict:
    try:
        ed = parse_date(body.expense_date)
    except ValueError as exc:
        raise HTTPException(400, f"Invalid date: {exc}")
    if not ed:
        raise HTTPException(400, "expense_date is required (YYYY-MM-DD).")
    res = await rmb_svc.submit_reimbursement_claim(
        user.id,
        category=body.category,
        learning_approval_id=body.learning_approval_id,
        claimed_amount=body.claimed_amount,
        expense_date=ed,
        attachment_id=body.attachment_id,
        receipt_number=body.receipt_number,
        description=body.description,
    )
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not submit reimbursement claim."))
    return res


@router.post("/claims/{claim_id}/approve")
async def approve_claim(claim_id: str, body: DecisionBody, user: User = Depends(get_current_user)) -> dict:
    res = await rmb_svc.decide_reimbursement_claim(user.id, claim_id=claim_id, decision="approve", reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not approve reimbursement claim."))
    return res


@router.post("/claims/{claim_id}/reject")
async def reject_claim(claim_id: str, body: DecisionBody, user: User = Depends(get_current_user)) -> dict:
    res = await rmb_svc.decide_reimbursement_claim(user.id, claim_id=claim_id, decision="reject", reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not reject reimbursement claim."))
    return res


@router.post("/claims/{claim_id}/cancel")
async def cancel_claim(claim_id: str, body: DecisionBody, user: User = Depends(get_current_user)) -> dict:
    res = await rmb_svc.cancel_reimbursement_claim(user.id, claim_id=claim_id, reason=body.reason)
    if res.get("unauthorized"):
        raise HTTPException(403, res.get("error", "Forbidden"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Could not cancel reimbursement claim."))
    return res
