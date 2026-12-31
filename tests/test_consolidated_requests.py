"""Phase 4B deterministic & mocked tests (0 live LLM calls):
- Exact IST calendar date window semantics (`this_month` != rolling 30 days, no future timestamps)
- Proof that the Phase 4A 0-LLM fast path is REMOVED from `classify_query`
- `get_consolidated_requests` MCP Read tool across all 5 categories & personal vs reviewer scope
- Multi-stage Stage-1 decision history & exclusion of HR Admin direct personal recordings
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from unittest.mock import AsyncMock

from app.security import hash_password
from core.timeutil import reference_today, today_local
from db import consolidated_requests_service as cons_svc
from db import reimbursement_service as rmb_svc
from db import wfh_workflow_service as wfh_svc
from db.department_repository import create_department
from db.models import LeaveRequest
from db.session import get_session
from db.user_repository import create_user
from graph import nodes
from mcp_server.client import mcp_client
from mcp_server.server import WRITE_TOOLS
from tests.conftest import needs_db


def _actor(u) -> dict:
    return {"id": u.id, "employee_id": u.employee_id, "name": u.name, "role": u.role}


def test_ist_calendar_date_windows():
    today = today_local()
    # this_month starts on the 1st of current calendar month, NOT rolling 30 days
    s_m, e_m, lbl_m = cons_svc.resolve_date_window("this_month")
    assert lbl_m and f"{today.replace(day=1).isoformat()} to {today.isoformat()}" in lbl_m
    assert s_m is not None and e_m is not None and s_m <= e_m

    # last_week is previous Mon-Sun
    this_mon = today - timedelta(days=today.weekday())
    exp_mon = this_mon - timedelta(days=7)
    exp_sun = this_mon - timedelta(days=1)
    _, _, lbl_lw = cons_svc.resolve_date_window("last_week")
    assert lbl_lw and exp_mon.isoformat() in lbl_lw and exp_sun.isoformat() in lbl_lw

    # recent defaults to last 7 days
    _, _, lbl_rec = cons_svc.resolve_date_window("recent")
    assert lbl_rec and "last 7 days" in lbl_rec


def test_partial_error_warning_is_explicit():
    md = cons_svc.format_consolidated_markdown(
        {
            "mode": "my_pending",
            "groups": {"leave": [], "wfh": [], "comp_off": [], "learning_approval": [], "reimbursement": []},
            "total": 0,
            "errors": ["WFH requests could not be retrieved (RuntimeError)."],
        },
        heading="Pending Requests",
    )
    assert "Partial retrieval warning" in md
    assert "WFH requests could not be retrieved" in md


async def test_zero_llm_fast_path_removed_classify_calls_llm(monkeypatch):
    mock_struct = AsyncMock(
        return_value=nodes.ClassifyQueryOutput(query_type="tool_needed", need_retrieval=False, need_tools=True)
    )
    monkeypatch.setattr("graph.nodes.invoke_llm_structured", mock_struct)

    out = await nodes.classify_query({
        "question": "Show all my pending requests",
        "user": {"id": "u-1", "name": "Asha", "role": "employee"},
    })
    assert mock_struct.await_count == 1, "classify_query MUST invoke LLM (0-LLM fast path must be removed)"
    assert out["query_type"] == "tool_needed"
    assert out["need_tools"] is True


async def test_mcp_catalog_has_45_tools():
    mcp_client._tool_catalog = None
    cat = await mcp_client._load_tool_catalog()
    names = {t["name"] for t in cat}
    assert len(names) == 45, f"Expected 45 MCP tools (44 + get_consolidated_requests), got {len(names)}"
    assert len(names & WRITE_TOOLS) == 24
    assert len(names - WRITE_TOOLS) == 21
    assert "get_consolidated_requests" in names


@needs_db
async def test_get_consolidated_requests_mcp_tool_scopes_and_history(schema):
    tag = uuid.uuid4().hex[:5]
    pw = hash_password("ConsPass4B!")
    adm = await create_user(
        name=f"Adm {tag}", email=f"c4b_adm.{tag}@t.io", password_hash=pw,
        role="hr_admin", department="Admin", employee_id=f"QA{tag.upper()}",
        joining_date=date(2022, 1, 1), employment_status="confirmed", probation_status="completed",
    )
    hr = await create_user(
        name=f"HR {tag}", email=f"c4b_hr.{tag}@t.io", password_hash=pw,
        role="dept_hr", department="Engineering", employee_id=f"QH{tag.upper()}",
        joining_date=date(2023, 1, 1), employment_status="confirmed", probation_status="completed",
    )
    dept = await create_department(adm, code=f"Q{tag[:3].upper()}", name=f"QEng {tag}", hr_user_id=hr.id)
    mgr = await create_user(
        name=f"Mgr {tag}", email=f"c4b_mgr.{tag}@t.io", password_hash=pw,
        role="manager", department=dept["name"], department_id=dept["id"], employee_id=f"QM{tag.upper()}",
        joining_date=date(2023, 6, 1), employment_status="confirmed", probation_status="completed",
    )
    emp = await create_user(
        name=f"Emp {tag}", email=f"c4b_emp.{tag}@t.io", password_hash=pw,
        role="employee", department=dept["name"], department_id=dept["id"], manager_id=mgr.employee_id,
        employee_id=f"QE{tag.upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed", office="Hyderabad", remote_compatible=True,
    )

    today = reference_today()
    fut = today + timedelta(days=10)
    while fut.weekday() >= 5 or (fut.month == 1 and fut.day in (1, 14, 15, 26)):
        fut += timedelta(days=1)

    wfh = await wfh_svc.submit_wfh_request(emp.id, start_date=fut, request_type="routine", reason="Focus")
    lrn = await rmb_svc.submit_learning_approval(emp.id, course_name="K8s Cert", purpose="Infra", estimated_amount="3000")
    lv_id = f"LV-B{tag.upper()}"
    async with get_session() as s:
        s.add(LeaveRequest(
            request_id=lv_id, employee_id=emp.employee_id, applicant_role="employee",
            department_id=dept["id"], manager_id=mgr.employee_id, hr_approver_id=hr.employee_id,
            leave_type="EL", start_date=fut + timedelta(days=5), end_date=fut + timedelta(days=12),
            working_days=6.0, reason="Extended", status="pending",
            requires_hr_approval=True, approval_stage="pending_dept_hr",
            manager_decision="approved", manager_decided_by=mgr.employee_id,
            manager_decided_at=cons_svc._utc_now(), submitted_date=today,
        ))
        s.add(LeaveRequest(
            request_id=f"LV-R{tag.upper()}", employee_id=adm.employee_id, applicant_role="hr_admin",
            leave_type="EL", start_date=fut, end_date=fut, working_days=1.0,
            reason="Personal", status="approved", approval_stage="completed",
            admin_decision="recorded", admin_decided_by=adm.employee_id,
            admin_decided_at=cons_svc._utc_now(), submitted_date=today,
        ))

    # Employee my_pending via MCP tool returns Leave + WFH + Learning together
    emp_res = (await mcp_client.call_tool("get_consolidated_requests", _actor(emp), scope="my_pending"))["result"]
    assert emp_res["total"] == 3
    assert len(emp_res["groups"]["wfh"]) == 1
    assert len(emp_res["groups"]["learning_approval"]) == 1
    assert len(emp_res["groups"]["leave"]) == 1

    # Category filter returns only WFH
    wfh_only = (await mcp_client.call_tool("get_consolidated_requests", _actor(emp), scope="my_pending", categories="wfh"))["result"]
    assert wfh_only["total"] == 1 and len(wfh_only["groups"]["wfh"]) == 1

    # Manager awaiting_my_approval returns WFH + Course (NOT Stage-2 Leave)
    mgr_q = (await mcp_client.call_tool("get_consolidated_requests", _actor(mgr), scope="awaiting_my_approval"))["result"]
    assert mgr_q["total"] == 2
    assert not any(r["id"] == lv_id for r in mgr_q["groups"]["leave"])

    # Manager decided_by_me includes Stage-1 approved Leave even though status is still pending!
    mgr_h = (await mcp_client.call_tool("get_consolidated_requests", _actor(mgr), scope="decided_by_me", decision="approved", date_range="recent"))["result"]
    assert any(r["id"] == lv_id for r in mgr_h["groups"]["leave"])
    assert mgr_h["date_range_label"] and "last 7 days" in mgr_h["date_range_label"]

    # HR Admin personal direct record is NOT included in decided_by_me
    adm_h = (await mcp_client.call_tool("get_consolidated_requests", _actor(adm), scope="decided_by_me", decision="approved"))["result"]
    assert not any(r["id"] == f"LV-R{tag.upper()}" for r in adm_h["groups"]["leave"])
