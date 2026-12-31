"""Phase 3A deterministic tests (ZERO LLM calls): Learning allowance, integer paise math,
concurrent reservation safety, private receipt validation & RBAC, claim lifecycle,
and Comp-off retroactive prior-authorization block.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import date, timedelta

from app.security import hash_password
from core.timeutil import reference_today
from db import comp_off_service as co_svc
from db import reimbursement_service as rmb_svc
from db.department_repository import create_department
from db.user_repository import create_user
from mcp_server.client import mcp_client
from mcp_server.server import WRITE_TOOLS
from tests.conftest import needs_db

_FAKE_PDF = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"
_FAKE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def _actor(u) -> dict:
    return {"id": u.id, "employee_id": u.employee_id, "name": u.name, "role": u.role}


def test_paise_math_and_receipt_magic_bytes():
    assert rmb_svc.inr_to_paise("₹4,000.50") == 400050
    assert rmb_svc.inr_to_paise("12000") == 1200000
    assert rmb_svc.paise_to_inr(850000) == "8500.00"
    assert rmb_svc.detect_safe_receipt_type(_FAKE_PDF) == ("application/pdf", ".pdf")
    assert rmb_svc.detect_safe_receipt_type(_FAKE_PNG) == ("image/png", ".png")
    try:
        rmb_svc.detect_safe_receipt_type(b"MZ\x90\x00fake-exe")
        assert False, "Executable bytes must be rejected"
    except ValueError:
        pass
    try:
        rmb_svc.detect_safe_receipt_type(b"<html>not a receipt</html>")
        assert False, "HTML must be rejected"
    except ValueError:
        pass


async def test_mcp_catalog_has_44_tools():
    mcp_client._tool_catalog = None
    cat = await mcp_client._load_tool_catalog()
    names = {t["name"] for t in cat}
    assert len(names) == 45, f"Expected 45 MCP tools, got {len(names)}"
    assert len(names & WRITE_TOOLS) == 24
    assert len(names - WRITE_TOOLS) == 21
    for t in (
        "get_allowance_balance", "get_reimbursement_requests",
        "request_learning_approval", "submit_reimbursement",
        "approve_reimbursement", "reject_reimbursement", "cancel_reimbursement",
    ):
        assert t in names


@needs_db
async def test_learning_allowance_lifecycle_receipt_privacy_and_concurrency(schema):
    tag = uuid.uuid4().hex[:6]
    pw = hash_password("Phase3APass!")
    adm = await create_user(
        name=f"Adm {tag}", email=f"r_adm.{tag}@t.io", password_hash=pw,
        role="hr_admin", department="Admin", employee_id=f"RA{tag[:4].upper()}",
        joining_date=date(2022, 1, 1), employment_status="confirmed", probation_status="completed",
    )
    hr = await create_user(
        name=f"HR {tag}", email=f"r_hr.{tag}@t.io", password_hash=pw,
        role="dept_hr", department="Engineering", employee_id=f"RH{tag[:4].upper()}",
        joining_date=date(2023, 1, 1), employment_status="confirmed", probation_status="completed",
    )
    dept = await create_department(adm, code=f"R{tag[:3].upper()}", name=f"REng {tag}", hr_user_id=hr.id)
    mgr = await create_user(
        name=f"Mgr {tag}", email=f"r_mgr.{tag}@t.io", password_hash=pw,
        role="manager", department=dept["name"], department_id=dept["id"], employee_id=f"RM{tag[:4].upper()}",
        joining_date=date(2023, 6, 1), employment_status="confirmed", probation_status="completed",
    )
    emp = await create_user(
        name=f"Emp {tag}", email=f"r_emp.{tag}@t.io", password_hash=pw,
        role="employee", department=dept["name"], department_id=dept["id"], manager_id=mgr.employee_id,
        employee_id=f"RE{tag[:4].upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed",
    )
    emp_prob = await create_user(
        name=f"Prob {tag}", email=f"r_prob.{tag}@t.io", password_hash=pw,
        role="employee", department=dept["name"], department_id=dept["id"], manager_id=mgr.employee_id,
        employee_id=f"RP{tag[:4].upper()}", joining_date=reference_today(),
        employment_status="probation", probation_status="on_probation",
    )
    emp_other = await create_user(
        name=f"Other {tag}", email=f"r_oth.{tag}@t.io", password_hash=pw,
        role="employee", department=dept["name"], department_id=dept["id"], manager_id=mgr.employee_id,
        employee_id=f"RO{tag[:4].upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed",
    )

    # 1. Probationary employee ineligible
    bal_p = await rmb_svc.get_allowance_balance(emp_prob.id)
    assert bal_p["eligible"] is False and bal_p["annual_entitlement_paise"] == 0
    assert (await rmb_svc.submit_learning_approval(emp_prob.id, course_name="Python", purpose="Skill", estimated_amount="3000"))["ok"] is False

    # 2. Eligible employee: ₹12,000 initially; pending course does NOT reserve
    lrn1 = await rmb_svc.submit_learning_approval(emp.id, course_name="AWS Cert", provider="AWS", purpose="Cloud architecture", estimated_amount="4000")
    assert lrn1["ok"] is True
    rid1 = lrn1["request"]["request_id"]
    assert (await rmb_svc.get_allowance_balance(emp.id))["reserved_amount"] == "0.00"

    # Self-approval & unauthorized HR rejection blocked
    assert (await rmb_svc.decide_learning_approval(emp.id, request_id=rid1, decision="approve"))["unauthorized"] is True
    assert (await rmb_svc.decide_learning_approval(hr.id, request_id=rid1, decision="approve"))["unauthorized"] is True

    # Manager approves -> reserves ₹4,000, available = ₹8,000
    ap1 = await rmb_svc.decide_learning_approval(mgr.id, request_id=rid1, decision="approve")
    assert ap1["ok"] is True
    b1 = await rmb_svc.get_allowance_balance(emp.id)
    assert b1["reserved_amount"] == "4000.00" and b1["available_amount"] == "8000.00"

    # Repeat approval fails
    assert (await rmb_svc.decide_learning_approval(mgr.id, request_id=rid1, decision="approve"))["ok"] is False

    # 3. Receipt upload & strict privacy (owner & HR Admin ok; manager, dept_hr, other employee denied)
    up = await rmb_svc.save_receipt_attachment(emp.id, original_filename="aws_invoice.pdf", content=_FAKE_PDF)
    assert up["ok"] is True
    att_id = up["attachment"]["attachment_id"]
    assert (await rmb_svc.read_receipt_attachment(emp.id, att_id)).get("ok") is True
    assert (await rmb_svc.read_receipt_attachment(adm.id, att_id)).get("ok") is True
    assert (await rmb_svc.read_receipt_attachment(mgr.id, att_id)).get("unauthorized") is True
    assert (await rmb_svc.read_receipt_attachment(hr.id, att_id)).get("unauthorized") is True
    assert (await rmb_svc.read_receipt_attachment(emp_other.id, att_id)).get("unauthorized") is True

    # 4. Submit reimbursement for ₹3,500 (<= ₹4,000 approved cap)
    today = reference_today()
    over = await rmb_svc.submit_reimbursement_claim(
        emp.id, learning_approval_id=rid1, claimed_amount="4500", expense_date=today, attachment_id=att_id
    )
    assert over["ok"] is False  # exceeds ₹4,000 cap

    clm = await rmb_svc.submit_reimbursement_claim(
        emp.id, learning_approval_id=rid1, claimed_amount="3500", expense_date=today, attachment_id=att_id, receipt_number="INV-101"
    )
    assert clm["ok"] is True
    cid = clm["claim"]["claim_id"]

    # Duplicate receipt / claim rejected
    assert (await rmb_svc.submit_reimbursement_claim(emp.id, learning_approval_id=rid1, claimed_amount="3500", expense_date=today, attachment_id=att_id))["ok"] is False

    # Manager cannot approve final reimbursement (HR Admin only)
    assert (await rmb_svc.decide_reimbursement_claim(mgr.id, claim_id=cid, decision="approve"))["unauthorized"] is True

    # Reject requires reason; releases attachment lock for resubmission while preserving ₹4,000 course reservation
    assert (await rmb_svc.decide_reimbursement_claim(adm.id, claim_id=cid, decision="reject", reason=""))["ok"] is False
    rej = await rmb_svc.decide_reimbursement_claim(adm.id, claim_id=cid, decision="reject", reason="Blurry receipt")
    assert rej["ok"] is True
    assert (await rmb_svc.get_allowance_balance(emp.id))["reserved_amount"] == "4000.00"

    # Resubmit corrected claim & HR Admin approves -> ₹3,500 utilized, ₹500 released, ₹8,500 available!
    clm2 = await rmb_svc.submit_reimbursement_claim(
        emp.id, learning_approval_id=rid1, claimed_amount="3500", expense_date=today, attachment_id=att_id, receipt_number="INV-101-CLEAR"
    )
    assert clm2["ok"] is True
    ap_rmb = await rmb_svc.decide_reimbursement_claim(adm.id, claim_id=clm2["claim"]["claim_id"], decision="approve")
    assert ap_rmb["ok"] is True and ap_rmb["released_unused_inr"] == "500.00"
    assert ap_rmb["claim"]["status_label"] == "Reimbursement Approved"
    b2 = await rmb_svc.get_allowance_balance(emp.id)
    assert b2["reserved_amount"] == "0.00" and b2["utilized_amount"] == "3500.00" and b2["available_amount"] == "8500.00"

    # Approved reimbursement cannot be cancelled by employee
    assert (await rmb_svc.cancel_reimbursement_claim(emp.id, claim_id=clm2["claim"]["claim_id"]))["ok"] is False

    # 5. Concurrent course approvals cannot exceed remaining ₹8,500
    c_a = await rmb_svc.submit_learning_approval(emp.id, course_name="Course A", purpose="Skill A", estimated_amount="6000")
    c_b = await rmb_svc.submit_learning_approval(emp.id, course_name="Course B", purpose="Skill B", estimated_amount="6000")
    assert c_a["ok"] and c_b["ok"]
    res_conc = await asyncio.gather(
        rmb_svc.decide_learning_approval(mgr.id, request_id=c_a["request"]["request_id"], decision="approve"),
        rmb_svc.decide_learning_approval(mgr.id, request_id=c_b["request"]["request_id"], decision="approve"),
    )
    assert sum(1 for r in res_conc if r.get("ok")) == 1

    # 6. Comp-off retroactive prior-authorization block (Phase 2C fix)
    past_sat = reference_today()
    while past_sat.weekday() != 5 or past_sat >= reference_today():
        past_sat -= timedelta(days=1)
    retro = await co_svc.authorize_holiday_work(mgr.id, employee_ref=emp.employee_id, work_date=past_sat, reason="Retroactive")
    assert retro["ok"] is False and "prior authorization required" in retro["error"].lower()
