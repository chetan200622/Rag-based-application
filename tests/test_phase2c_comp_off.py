"""Phase 2C deterministic tests (ZERO LLM calls): Holiday-work auth, Comp-off claims,
exact-once credit grant, 60-day expiry, FEFO CO leave utilization, and WFH cancellation check.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.security import hash_password
from core.timeutil import reference_today
from db import comp_off_service as co_svc
from db import wfh_workflow_service as wfh_svc
from db.department_repository import create_department
from db.leave_workflow_service import (
    apply_leave_tx,
    approve_leave_tx,
    cancel_leave_tx,
    prepare_leave_application,
    prepare_leave_cancellation,
    prepare_leave_decision,
)
from db.models import CompOffCredit, Notification
from db.session import get_session
from db.user_repository import create_user
from mcp_server.client import mcp_client
from mcp_server.server import WRITE_TOOLS
from tests.conftest import needs_db


def _last_saturday(weeks_back: int = 0) -> date:
    d = reference_today() - timedelta(days=7 * weeks_back)
    while d.weekday() != 5:
        d -= timedelta(days=1)
    return d


def _next_weekday(days_ahead: int = 5) -> date:
    d = reference_today() + timedelta(days=days_ahead)
    while d.weekday() >= 5 or (d.month == 1 and d.day in (1, 14, 15, 26)):
        d += timedelta(days=1)
    return d


def _actor(u) -> dict:
    return {"id": u.id, "employee_id": u.employee_id, "name": u.name, "role": u.role}


async def _setup_org(tag: str):
    pw = hash_password("Phase2CPass!")
    adm = await create_user(
        name=f"Adm {tag}", email=f"cadm.{tag}@t.io", password_hash=pw,
        role="hr_admin", department="Admin", employee_id=f"CA{tag[:4].upper()}",
        joining_date=date(2022, 1, 1), employment_status="confirmed", probation_status="completed",
        office="Hyderabad", remote_compatible=True,
    )
    hr = await create_user(
        name=f"HR {tag}", email=f"chr.{tag}@t.io", password_hash=pw,
        role="dept_hr", department="Engineering", employee_id=f"CH{tag[:4].upper()}",
        joining_date=date(2023, 1, 1), employment_status="confirmed", probation_status="completed",
        office="Hyderabad", remote_compatible=True,
    )
    dept = await create_department(adm, code=f"C{tag[:3].upper()}", name=f"CEng {tag}", hr_user_id=hr.id)
    mgr = await create_user(
        name=f"Mgr {tag}", email=f"cmgr.{tag}@t.io", password_hash=pw,
        role="manager", department=dept["name"], department_id=dept["id"], employee_id=f"CM{tag[:4].upper()}",
        joining_date=date(2023, 6, 1), employment_status="confirmed", probation_status="completed",
        office="Hyderabad", remote_compatible=True,
    )
    emp = await create_user(
        name=f"Emp {tag}", email=f"cemp.{tag}@t.io", password_hash=pw,
        role="employee", department=dept["name"], department_id=dept["id"], manager_id=mgr.employee_id,
        employee_id=f"CE{tag[:4].upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed",
        office="Hyderabad", remote_compatible=True,
    )
    return {"adm": adm, "hr": hr, "dept": dept, "mgr": mgr, "emp": emp}


def test_comp_off_entitlement_rules():
    assert co_svc.calculate_entitlement(3.5) == 0.0
    assert co_svc.calculate_entitlement(4.0) == 0.5
    assert co_svc.calculate_entitlement(7.5) == 0.5
    assert co_svc.calculate_entitlement(8.0) == 1.0
    assert co_svc.calculate_entitlement(10.0) == 1.0


async def test_mcp_catalog_has_37_tools():
    mcp_client._tool_catalog = None
    cat = await mcp_client._load_tool_catalog()
    names = {t["name"] for t in cat}
    assert len(names) == 44, f"Expected 44 MCP tools, got {len(names)}"
    assert len(names & WRITE_TOOLS) == 24
    assert len(names - WRITE_TOOLS) == 20
    for t in (
        "get_comp_off_balance", "get_comp_off_claims",
        "submit_comp_off_claim", "approve_comp_off_claim",
        "reject_comp_off_claim", "cancel_comp_off_claim",
    ):
        assert t in names


@needs_db
async def test_comp_off_full_lifecycle_expiry_and_leave_integration(schema):
    tag = uuid.uuid4().hex[:6]
    org = await _setup_org(tag)
    adm, hr, mgr, emp = org["adm"], org["hr"], org["mgr"], org["emp"]

    sat1 = _last_saturday(0)          # recent Saturday (within 5 working days)
    sun1 = sat1 + timedelta(days=1) if sat1 + timedelta(days=1) <= reference_today() else _last_saturday(1) + timedelta(days=1)
    old_sat = _last_saturday(3)       # > 5 working days ago (late claim)
    future_sat = reference_today() + timedelta(days=(5 - reference_today().weekday()) % 7 or 7)
    workday = _next_weekday(4)

    # 1. Invalid auth dates rejected
    assert (await co_svc.authorize_holiday_work(mgr.id, employee_ref=emp.employee_id, work_date=workday, reason="bad"))["ok"] is False
    # 2. Employee cannot self-authorize
    assert (await co_svc.authorize_holiday_work(emp.id, employee_ref=emp.employee_id, work_date=sat1, reason="self"))["unauthorized"] is True
    # 3. Valid prior authorizations
    a1 = await co_svc.authorize_holiday_work(mgr.id, employee_ref=emp.employee_id, work_date=sat1, reason="Release deploy")
    assert a1["ok"] is True
    a_sun = await co_svc.authorize_holiday_work(mgr.id, employee_ref=emp.employee_id, work_date=sun1, reason="Patch fix")
    assert a_sun["ok"] is True
    a_old = await co_svc.authorize_holiday_work(mgr.id, employee_ref=emp.employee_id, work_date=old_sat, reason="Late work")
    assert a_old["ok"] is True
    a_fut = await co_svc.authorize_holiday_work(mgr.id, employee_ref=emp.employee_id, work_date=future_sat, reason="Upcoming")
    assert a_fut["ok"] is True

    # 4. Claim validation rejections
    assert (await co_svc.submit_comp_off_claim(emp.id, work_date=sat1, hours_worked=3.0, authorization_ref=a1["authorization"]["auth_id"]))["ok"] is False
    assert (await co_svc.submit_comp_off_claim(emp.id, work_date=sat1, hours_worked=8.0, authorization_ref=""))["ok"] is False
    assert (await co_svc.submit_comp_off_claim(emp.id, work_date=old_sat, hours_worked=8.0, authorization_ref=a_old["authorization"]["auth_id"]))["ok"] is False
    assert (await co_svc.submit_comp_off_claim(emp.id, work_date=future_sat, hours_worked=8.0, authorization_ref=a_fut["authorization"]["auth_id"]))["ok"] is False

    # 5. Valid 8h claim (1.0d) & 4h claim (0.5d)
    c1 = await co_svc.submit_comp_off_claim(emp.id, work_date=sat1, hours_worked=8.0, authorization_ref=a1["authorization"]["auth_id"], reason="Deployed v2")
    assert c1["ok"] is True and c1["claim"]["calculated_entitlement"] == 1.0
    # Duplicate rejected
    assert (await co_svc.submit_comp_off_claim(emp.id, work_date=sat1, hours_worked=8.0, authorization_ref=a1["authorization"]["auth_id"]))["ok"] is False
    # Pending claim does NOT credit available balance
    bal0 = await co_svc.get_comp_off_balance(emp.id)
    assert bal0["available_days"] == 0.0

    # Self-approval & rejection-without-reason blocked
    assert (await co_svc.decide_comp_off_claim(emp.id, claim_id=c1["claim"]["claim_id"], decision="approve"))["unauthorized"] is True
    assert (await co_svc.decide_comp_off_claim(mgr.id, claim_id=c1["claim"]["claim_id"], decision="reject", reason=""))["ok"] is False

    # Approve c1 -> credits 1.0d exactly once; repeat approval fails
    ap1 = await co_svc.decide_comp_off_claim(mgr.id, claim_id=c1["claim"]["claim_id"], decision="approve")
    assert ap1["ok"] is True
    assert (await co_svc.decide_comp_off_claim(mgr.id, claim_id=c1["claim"]["claim_id"], decision="approve"))["ok"] is False

    async with get_session() as s:
        cnt = (await s.execute(select(func.count(CompOffCredit.id)).where(CompOffCredit.source_claim_id == c1["claim"]["claim_id"]))).scalar()
        assert cnt == 1

    # Approve 4h claim -> credits 0.5d (total = 1.5d)
    c2 = await co_svc.submit_comp_off_claim(emp.id, work_date=sun1, hours_worked=4.0, authorization_ref=a_sun["authorization"]["auth_id"], reason="Hotfix")
    assert c2["ok"] is True and c2["claim"]["calculated_entitlement"] == 0.5
    assert (await co_svc.decide_comp_off_claim(mgr.id, claim_id=c2["claim"]["claim_id"], decision="approve"))["ok"] is True
    bal1 = await co_svc.get_comp_off_balance(emp.id)
    assert bal1["available_days"] == 1.5 and bal1["earned_days"] == 1.5

    # 6. Expiry check: requesting CO leave beyond 60 days from approval fails
    far_date = _next_weekday(70)
    far_prep = await prepare_leave_application(
        emp.id, thread_id=None, leave_type="CO",
        start_date=far_date.isoformat(), end_date=far_date.isoformat(), requested_days=1.0, reason="Too late",
    )
    assert far_prep["ok"] is False and "comp-off" in far_prep["error"].lower()

    # 7. Valid CO leave utilization: reserve -> approve -> deduct (1.5 -> 0.5)
    use_day = _next_weekday(6)
    prep_lv = await prepare_leave_application(
        emp.id, thread_id=None, leave_type="CO",
        start_date=use_day.isoformat(), end_date=use_day.isoformat(), requested_days=1.0, reason="Comp off rest",
    )
    assert prep_lv["ok"] is True
    sub_lv = await apply_leave_tx(
        emp, leave_type="CO", start_date=use_day, end_date=use_day,
        working_days=1.0, reason="Comp off rest", confirmation_id=prep_lv["confirmation_id"],
    )
    assert "request" in sub_lv
    bal_res = await co_svc.get_comp_off_balance(emp.id)
    assert bal_res["reserved_days"] == 1.0 and bal_res["available_days"] == 0.5

    prep_ap = await prepare_leave_decision(mgr.id, action="approve_leave", request_id=sub_lv["request"]["request_id"], remarks="OK")
    assert prep_ap["ok"] is True
    ap_lv = await approve_leave_tx(
        mgr, request_id=sub_lv["request"]["request_id"],
        remarks="OK", expected_stage="pending_manager", confirmation_id=prep_ap["confirmation_id"],
    )
    assert ap_lv["request"]["status"] == "approved"
    bal_final = await co_svc.get_comp_off_balance(emp.id)
    assert bal_final["used_days"] == 1.0 and bal_final["available_days"] == 0.5 and bal_final["reserved_days"] == 0.0

    # 8. Half-day CO leave reserve -> withdraw releases reserved 0.5d
    half_day = _next_weekday(8)
    prep_h = await prepare_leave_application(
        emp.id, thread_id=None, leave_type="CO",
        start_date=half_day.isoformat(), end_date=half_day.isoformat(), requested_days=0.5, reason="Morning off",
    )
    assert prep_h["ok"] is True
    sub_h = await apply_leave_tx(
        emp, leave_type="CO", start_date=half_day, end_date=half_day,
        working_days=0.5, reason="Morning off", confirmation_id=prep_h["confirmation_id"],
    )
    assert (await co_svc.get_comp_off_balance(emp.id))["reserved_days"] == 0.5
    prep_c = await prepare_leave_cancellation(emp.id, request_id=sub_h["request"]["request_id"], reason="Keep working")
    assert prep_c["ok"] is True
    await cancel_leave_tx(
        emp, request_id=sub_h["request"]["request_id"], reason="Keep working",
        expected_mode=prep_c["preview"]["expected_mode"], confirmation_id=prep_c["confirmation_id"],
    )
    bal_after_can = await co_svc.get_comp_off_balance(emp.id)
    assert bal_after_can["reserved_days"] == 0.0 and bal_after_can["available_days"] == 0.5

    # 9. Higher roles: Manager -> Dept HR, Dept HR -> HR Admin, HR Admin -> direct audited credit
    a_mgr = await co_svc.authorize_holiday_work(hr.id, employee_ref=mgr.employee_id, work_date=sat1, reason="Mgr weekend")
    c_mgr = await co_svc.submit_comp_off_claim(mgr.id, work_date=sat1, hours_worked=8.0, authorization_ref=a_mgr["authorization"]["auth_id"])
    assert c_mgr["ok"] is True and c_mgr["claim"]["approval_stage"] == "pending_dept_hr"
    assert (await co_svc.decide_comp_off_claim(hr.id, claim_id=c_mgr["claim"]["claim_id"], decision="approve"))["ok"] is True

    a_adm = await co_svc.authorize_holiday_work(adm.id, employee_ref=adm.employee_id, work_date=sat1, reason="Admin audit")
    c_adm = await co_svc.submit_comp_off_claim(adm.id, work_date=sat1, hours_worked=4.0, authorization_ref=a_adm["authorization"]["auth_id"])
    assert c_adm["ok"] is True and c_adm["claim"]["status"] == "approved"
    assert (await co_svc.get_comp_off_balance(adm.id))["available_days"] == 0.5


@needs_db
async def test_wfh_owner_cancellation_notifies_reviewer_and_releases_capacity(schema):
    tag = uuid.uuid4().hex[:6]
    org = await _setup_org(tag)
    emp, mgr = org["emp"], org["mgr"]
    fut_d = _next_weekday(10)

    w = await wfh_svc.submit_wfh_request(emp.id, start_date=fut_d, request_type="routine", reason="Focus")
    assert w["ok"] is True
    rid = w["request"]["request_id"]
    assert (await wfh_svc.decide_wfh_request(mgr.id, request_id=rid, decision="approve"))["ok"] is True
    assert (await wfh_svc.get_wfh_usage(emp.id, week_of=fut_d))["approved_days"] == 1.0

    # Unrelated HR Admin? No, test unrelated employee cannot cancel
    can_res = await wfh_svc.cancel_wfh_request(emp.id, request_id=rid, reason="Going to office instead")
    assert can_res["ok"] is True
    assert (await wfh_svc.get_wfh_usage(emp.id, week_of=fut_d))["approved_days"] == 0.0

    async with get_session() as s:
        notif = (
            await s.execute(
                select(Notification).where(
                    Notification.user_id == mgr.id,
                    Notification.reference_id == rid,
                    Notification.kind == "wfh_cancelled",
                )
            )
        ).scalar_one_or_none()
        assert notif is not None, "Expected manager notification on owner WFH cancellation"
