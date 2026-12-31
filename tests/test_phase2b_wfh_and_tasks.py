"""Phase 2B automated tests: 4-role task completion + WFH eligibility, limits, workflow & conflicts."""
from __future__ import annotations

import asyncio
import uuid
from datetime import date, timedelta

import pytest

from app.security import hash_password
from core.timeutil import reference_today
from db import mcp_admin_service as admin_mcp
from db import task_repository as task_repo
from db import wfh_workflow_service as wfh_svc
from db.department_repository import create_department
from db.leave_workflow_service import prepare_leave_application
from db.models import LeaveBalance, WfhRequest
from db.session import get_session
from db.user_repository import create_user
from mcp_server.client import mcp_client
from tests.conftest import needs_db


def _next_weekdays(count: int = 5, start_after: int = 3) -> list[date]:
    """Return `count` upcoming weekdays starting at least `start_after` days from reference_today()."""
    cur = reference_today() + timedelta(days=start_after)
    days: list[date] = []
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _next_monday_week(weeks_ahead: int = 3) -> list[date]:
    """Return [Mon, Tue, Wed, Thu, Fri] of a future Monday-Sunday week avoiding 2027-01 holidays."""
    d = reference_today() + timedelta(days=7 * weeks_ahead)
    while d.weekday() != 0:
        d += timedelta(days=1)
    # Shift forward if overlapping Jan 2027 holidays
    while any(x.month == 1 and x.day in (1, 14, 15, 26) for x in [d + timedelta(days=i) for i in range(5)]):
        d += timedelta(days=7)
    return [d + timedelta(days=i) for i in range(5)]


async def _setup_org(tag: str):
    pw = hash_password("Phase2BPass!")
    adm = await create_user(
        name=f"Adm {tag}", email=f"adm.{tag}@p2b.io", password_hash=pw,
        role="hr_admin", department="Admin", employee_id=f"BA{tag[:4].upper()}",
        joining_date=date(2022, 1, 1), employment_status="confirmed", probation_status="completed",
        office="Hyderabad", remote_compatible=True,
    )
    hr_eng = await create_user(
        name=f"HREng {tag}", email=f"hre.{tag}@p2b.io", password_hash=pw,
        role="dept_hr", department="Engineering", employee_id=f"BHE{tag[:4].upper()}",
        joining_date=date(2023, 1, 1), employment_status="confirmed", probation_status="completed",
        office="Hyderabad", remote_compatible=True,
    )
    hr_fin = await create_user(
        name=f"HRFin {tag}", email=f"hrf.{tag}@p2b.io", password_hash=pw,
        role="dept_hr", department="Finance", employee_id=f"BHF{tag[:4].upper()}",
        joining_date=date(2023, 1, 1), employment_status="confirmed", probation_status="completed",
        office="Visakhapatnam", remote_compatible=True,
    )
    d_eng = await create_department(adm, code=f"BE{tag[:3].upper()}", name=f"BEng {tag}", hr_user_id=hr_eng.id)
    d_fin = await create_department(adm, code=f"BF{tag[:3].upper()}", name=f"BFin {tag}", hr_user_id=hr_fin.id)
    mgr = await create_user(
        name=f"Mgr {tag}", email=f"mgr.{tag}@p2b.io", password_hash=pw,
        role="manager", department=d_eng["name"], department_id=d_eng["id"], employee_id=f"BM{tag[:4].upper()}",
        joining_date=date(2023, 6, 1), employment_status="confirmed", probation_status="completed",
        office="Hyderabad", remote_compatible=True,
    )
    emp = await create_user(
        name=f"Emp {tag}", email=f"emp.{tag}@p2b.io", password_hash=pw,
        role="employee", department=d_eng["name"], department_id=d_eng["id"], manager_id=mgr.employee_id,
        employee_id=f"BE1{tag[:4].upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed",
        office="Hyderabad", remote_compatible=True,
    )
    emp_prob = await create_user(
        name=f"Prob {tag}", email=f"prob.{tag}@p2b.io", password_hash=pw,
        role="employee", department=d_eng["name"], department_id=d_eng["id"], manager_id=mgr.employee_id,
        employee_id=f"BP{tag[:4].upper()}", joining_date=reference_today(),
        employment_status="probation", probation_status="on_probation",
        office="Hyderabad", remote_compatible=True,
    )
    emp_intern = await create_user(
        name=f"Intern {tag}", email=f"int.{tag}@p2b.io", password_hash=pw,
        role="employee", department=d_eng["name"], department_id=d_eng["id"], manager_id=mgr.employee_id,
        employee_id=f"BI{tag[:4].upper()}", joining_date=reference_today(),
        employment_type="intern", employment_status="confirmed", probation_status="not_applicable",
        office="Hyderabad", remote_compatible=True,
    )
    emp_onsite = await create_user(
        name=f"Onsite {tag}", email=f"ons.{tag}@p2b.io", password_hash=pw,
        role="employee", department=d_eng["name"], department_id=d_eng["id"], manager_id=mgr.employee_id,
        employee_id=f"BO{tag[:4].upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed",
        office="Visakhapatnam", remote_compatible=False,
    )
    return {
        "adm": adm, "hr_eng": hr_eng, "hr_fin": hr_fin,
        "d_eng": d_eng, "d_fin": d_fin, "mgr": mgr, "emp": emp,
        "emp_prob": emp_prob, "emp_intern": emp_intern, "emp_onsite": emp_onsite,
    }


def _actor(u) -> dict:
    return {"id": u.id, "employee_id": u.employee_id, "name": u.name, "role": u.role}


# ---------------------------------------------------------------------------
# 1. Task Completion For All 4 Roles
# ---------------------------------------------------------------------------


@needs_db
async def test_task_completion_all_four_roles_and_title_resolution(schema):
    tag = uuid.uuid4().hex[:6]
    org = await _setup_org(tag)
    adm, hr_eng, mgr, emp = org["adm"], org["hr_eng"], org["mgr"], org["emp"]

    # Assign tasks to all 4 roles from higher/authorized roles
    t_emp = (await task_repo.assign_tasks(mgr, title="API testing suite", assignees=[emp.employee_id]))["tasks"][0]
    t_emp2 = (await task_repo.assign_tasks(mgr, title="Documentation update", assignees=[emp.employee_id]))["tasks"][0]
    t_mgr = (await task_repo.assign_tasks(hr_eng, title="Quarterly hiring review", assignees=[mgr.employee_id]))["tasks"][0]
    t_hr = (await task_repo.assign_tasks(adm, title="Policy compliance audit", assignees=[hr_eng.employee_id]))["tasks"][0]
    t_adm = (await task_repo.assign_tasks(adm, title="Board deck prep", assignees=[adm.employee_id]))["tasks"][0]

    # Each assignee can complete their own task (status normalized: 'completed' -> 'done')
    for user, t_id, q in (
        (emp, t_emp["id"], "API testing"),
        (mgr, t_mgr["id"], "Quarterly hiring"),
        (hr_eng, t_hr["id"], "Policy compliance"),
        (adm, t_adm["id"], "Board deck"),
    ):
        prep = await admin_mcp.prepare_update_task(user.id, thread_id=None, task_id=None, task_query=q, status="completed")
        assert prep["ok"] is True, f"Failed for {user.role}: {prep}"
        assert prep["preview"]["task_id"] == t_id
        assert prep["preview"]["status"] == "done"
        res = (await mcp_client.call_tool(
            "update_task", _actor(user), task_id=t_id, status="done", confirmation_id=prep["confirmation_id"]
        ))["result"]
        assert res["task"]["status"] == "done"

    # Ordinal resolution ("first task") selects open task t_emp2 -> In Progress
    prep_ord = await admin_mcp.prepare_update_task(emp.id, thread_id=None, task_id=None, task_query="first task", status="In Progress")
    assert prep_ord["ok"] is True and prep_ord["preview"]["task_id"] == t_emp2["id"]
    assert prep_ord["preview"]["status"] == "in_progress"

    # Employee cannot edit priority/details of task assigned by manager
    deny_edit = await admin_mcp.prepare_update_task(emp.id, thread_id=None, task_id=t_emp2["id"], priority="urgent")
    assert deny_edit["ok"] is False and deny_edit.get("unauthorized") is True

    # Unrelated employee cannot complete another user's task
    deny_other = await admin_mcp.prepare_update_task(org["emp_prob"].id, thread_id=None, task_id=t_emp2["id"], status="done")
    assert deny_other["ok"] is False and deny_other.get("unauthorized") is True


# ---------------------------------------------------------------------------
# 2. WFH Eligibility, Weekly Limit, Holidays & Concurrency
# ---------------------------------------------------------------------------


@needs_db
async def test_wfh_eligibility_and_weekly_limit_rules(schema):
    tag = uuid.uuid4().hex[:6]
    org = await _setup_org(tag)
    emp, mgr = org["emp"], org["mgr"]
    mon, tue, wed, thu, fri = _next_monday_week(3)

    # Ineligible roles rejected
    for u in (org["emp_prob"], org["emp_intern"], org["emp_onsite"]):
        el = await wfh_svc.get_wfh_eligibility(u.id, start_date=mon)
        assert el["eligible"] is False

    # Holiday & weekend rejected (Visakhapatnam 2027-01-15, Hyderabad 2027-01-14)
    el_hyd = await wfh_svc.get_wfh_eligibility(emp.id, start_date=date(2027, 1, 14))
    assert el_hyd["eligible"] is False and "holiday" in " ".join(el_hyd["failed_reasons"]).lower()
    el_sat = await wfh_svc.get_wfh_eligibility(emp.id, start_date=mon + timedelta(days=5))
    assert el_sat["eligible"] is False and "weekend" in " ".join(el_sat["failed_reasons"]).lower()

    # Same-day routine WFH blocked; emergency same-day allowed
    today = reference_today()
    if today.weekday() < 5:
        el_same = await wfh_svc.get_wfh_eligibility(emp.id, start_date=today, request_type="routine")
        assert el_same["eligible"] is False
        el_emerg = await wfh_svc.get_wfh_eligibility(emp.id, start_date=today, request_type="emergency")
        assert el_emerg["eligible"] is True

    # Mon + Wed submitted & approved -> Fri routine WFH blocked (2-day/week limit, HR-02 §2.10)
    r1 = await wfh_svc.submit_wfh_request(emp.id, start_date=mon, request_type="routine", reason="Deep work")
    assert r1["ok"] is True
    r2 = await wfh_svc.submit_wfh_request(emp.id, start_date=wed, request_type="routine", reason="Focus day")
    assert r2["ok"] is True
    assert (await wfh_svc.decide_wfh_request(mgr.id, request_id=r1["request"]["request_id"], decision="approve"))["ok"] is True
    assert (await wfh_svc.decide_wfh_request(mgr.id, request_id=r2["request"]["request_id"], decision="approve"))["ok"] is True

    r3_blocked = await wfh_svc.submit_wfh_request(emp.id, start_date=fri, request_type="routine", reason="Third day")
    assert r3_blocked["ok"] is False and "limit" in r3_blocked["error"].lower()

    # Duplicate date blocked
    dup = await wfh_svc.submit_wfh_request(emp.id, start_date=mon, request_type="routine", reason="Dup")
    assert dup["ok"] is False

    # Extended 3rd day requires written justification (>=10 chars) and routes Manager -> Dept HR
    ext_short = await wfh_svc.submit_wfh_request(emp.id, start_date=fri, request_type="extended", reason="short")
    assert ext_short["ok"] is False
    ext_ok = await wfh_svc.submit_wfh_request(emp.id, start_date=fri, request_type="extended", reason="Client migration support from secure home office")
    assert ext_ok["ok"] is True and ext_ok["request"]["approval_stage"] == "pending_manager"
    s1 = await wfh_svc.decide_wfh_request(mgr.id, request_id=ext_ok["request"]["request_id"], decision="approve")
    assert s1["ok"] is True and s1["request"]["approval_stage"] == "pending_dept_hr"
    s2 = await wfh_svc.decide_wfh_request(org["hr_eng"].id, request_id=ext_ok["request"]["request_id"], decision="approve")
    assert s2["ok"] is True and s2["request"]["status"] == "approved"

    # Cancellation of future approved WFH releases weekly capacity
    can = await wfh_svc.cancel_wfh_request(emp.id, request_id=ext_ok["request"]["request_id"], reason="Plans changed")
    assert can["ok"] is True
    usage = await wfh_svc.get_wfh_usage(emp.id, week_of=mon)
    assert usage["approved_days"] == 2.0 and usage["remaining_days"] == 0.0


@needs_db
async def test_wfh_concurrent_submissions_respect_weekly_limit(schema):
    tag = uuid.uuid4().hex[:6]
    org = await _setup_org(tag)
    emp = org["emp"]
    mon, tue, wed, _, _ = _next_monday_week(5)

    results = await asyncio.gather(
        wfh_svc.submit_wfh_request(emp.id, start_date=mon, request_type="routine", reason="Concurrent 1"),
        wfh_svc.submit_wfh_request(emp.id, start_date=tue, request_type="routine", reason="Concurrent 2"),
        wfh_svc.submit_wfh_request(emp.id, start_date=wed, request_type="routine", reason="Concurrent 3"),
    )
    ok_count = sum(1 for r in results if r.get("ok"))
    assert ok_count == 2, f"Expected exactly 2 accepted under concurrency, got {ok_count}: {results}"


# ---------------------------------------------------------------------------
# 3. Cross-Module Leave <-> WFH Conflict & 4-Role Approval Security
# ---------------------------------------------------------------------------


@needs_db
async def test_wfh_leave_conflict_and_four_role_security(schema):
    tag = uuid.uuid4().hex[:6]
    org = await _setup_org(tag)
    emp, mgr, hr_eng, hr_fin, adm = org["emp"], org["mgr"], org["hr_eng"], org["hr_fin"], org["adm"]
    mon, tue, wed, _, _ = _next_monday_week(4)

    async with get_session() as s:
        s.add(LeaveBalance(
            employee_id=emp.employee_id, leave_type="EL", leave_year=mon.year,
            allocated_days=12.0, used_days=0.0, remaining_days=12.0, reserved_days=0.0,
        ))

    # Submit WFH on Monday
    w_emp = await wfh_svc.submit_wfh_request(emp.id, start_date=mon, request_type="routine", reason="Home errand")
    assert w_emp["ok"] is True

    # Leave application overlapping Monday WFH must be rejected without auto-cancelling WFH
    lv_conflict = await prepare_leave_application(
        emp.id, thread_id=None, leave_type="EL",
        start_date=mon.isoformat(), end_date=mon.isoformat(), requested_days=1.0, reason="Trip",
    )
    assert lv_conflict["ok"] is False and "wfh" in lv_conflict["error"].lower()

    # Rejection requires mandatory reason; unrelated Dept HR denied; self-approval denied
    no_reason = await wfh_svc.decide_wfh_request(mgr.id, request_id=w_emp["request"]["request_id"], decision="reject", remarks="")
    assert no_reason["ok"] is False
    self_app = await wfh_svc.decide_wfh_request(emp.id, request_id=w_emp["request"]["request_id"], decision="approve")
    assert self_app["ok"] is False and self_app.get("unauthorized") is True
    other_hr = await wfh_svc.decide_wfh_request(hr_fin.id, request_id=w_emp["request"]["request_id"], decision="approve")
    assert other_hr["ok"] is False and other_hr.get("unauthorized") is True

    # Manager -> Dept HR route
    w_mgr = await wfh_svc.submit_wfh_request(mgr.id, start_date=tue, request_type="routine", reason="Planning")
    assert w_mgr["ok"] is True and w_mgr["request"]["approval_stage"] == "pending_dept_hr"
    assert (await wfh_svc.decide_wfh_request(hr_eng.id, request_id=w_mgr["request"]["request_id"], decision="approve"))["ok"] is True

    # Dept HR -> HR Admin route
    w_hr = await wfh_svc.submit_wfh_request(hr_eng.id, start_date=wed, request_type="routine", reason="Focus")
    assert w_hr["ok"] is True and w_hr["request"]["approval_stage"] == "pending_hr_admin"
    assert (await wfh_svc.decide_wfh_request(adm.id, request_id=w_hr["request"]["request_id"], decision="approve"))["ok"] is True

    # HR Admin -> direct audited recording
    w_adm = await wfh_svc.submit_wfh_request(adm.id, start_date=tue, request_type="routine", reason="Admin focus")
    assert w_adm["ok"] is True and w_adm["request"]["status"] == "approved" and w_adm["request"]["approval_stage"] == "completed"

    # Confirmation-gated MCP apply_wfh + duplicate replay blocked
    prep = await wfh_svc.prepare_wfh_application(emp.id, thread_id=None, start_date=wed.isoformat(), reason="MCP WFH")
    assert prep["ok"] is True
    exec1 = (await mcp_client.call_tool(
        "apply_wfh", _actor(emp), start_date=wed.isoformat(), end_date=wed.isoformat(),
        request_type="routine", reason="MCP WFH", confirmation_id=prep["confirmation_id"],
    ))["result"]
    assert exec1["ok"] is True
    replay = (await mcp_client.call_tool(
        "apply_wfh", _actor(emp), start_date=wed.isoformat(), end_date=wed.isoformat(),
        request_type="routine", reason="MCP WFH", confirmation_id=prep["confirmation_id"],
    ))["result"]
    assert "error" in replay
