"""Phase 5 tests: multi-tool MCP execution, routing, deterministic eligibility, holidays, and read-only safety."""
import json
from datetime import date
from pathlib import Path

import pytest
from langchain_core.documents import Document as LCDocument
from sqlalchemy import func, select

from core.leave_policy import (
    calculate_working_days,
    detect_policy_rule_conflicts,
    required_notice_and_approval,
    working_days_notice_between,
)
from graph.routing import route_decision, verify_answer_function
from mcp_server.client import PlannedToolCall, mcp_client
from tests.conftest import needs_db


def _actor(user):
    return {"id": user.id, "employee_id": user.employee_id, "name": user.name, "role": user.role}


# ---------------------------------------------------------------------------
# Pure unit tests: policy math, holidays, routing, conflicts
# ---------------------------------------------------------------------------


def test_working_days_office_holidays_hr12():
    # HR-12 §12.8 & T28: Visakhapatnam Jan 14-18, 2027 -> excludes Jan 15 holiday + Sat/Sun -> 2 working days
    vzg = calculate_working_days(date(2027, 1, 14), date(2027, 1, 18), office="Visakhapatnam")
    assert vzg["working_days"] == 2.0
    assert vzg["excluded_weekends"] == 2
    assert [h["date"] for h in vzg["excluded_holidays"]] == ["2027-01-15"]

    # Hyderabad excludes Jan 14 holiday + Sat/Sun, counts Jan 15 -> 2 working days
    hyd = calculate_working_days(date(2027, 1, 14), date(2027, 1, 18), office="Hyderabad")
    assert hyd["working_days"] == 2.0
    assert [h["date"] for h in hyd["excluded_holidays"]] == ["2027-01-14"]

    # Republic Day Jan 26 is common to both offices
    rep = calculate_working_days(date(2027, 1, 25), date(2027, 1, 27), office="Visakhapatnam")
    assert rep["working_days"] == 2.0
    assert [h["date"] for h in rep["excluded_holidays"]] == ["2027-01-26"]


def test_notice_and_approval_tiers():
    assert required_notice_and_approval("EL", 2.0)["required_notice_working_days"] == 2
    assert required_notice_and_approval("EL", 2.0)["required_approvers"] == ["manager"]
    assert required_notice_and_approval("EL", 5.0)["required_notice_working_days"] == 5
    assert required_notice_and_approval("EL", 5.0)["required_approvers"] == ["manager"]
    assert required_notice_and_approval("EL", 7.0)["required_notice_working_days"] == 10
    assert required_notice_and_approval("EL", 7.0)["required_approvers"] == ["manager", "hr"]
    assert required_notice_and_approval("LWP", 3.0)["required_approvers"] == ["manager", "hr"]
    assert required_notice_and_approval("SL", 3.0)["medical_certificate_required"] is True
    assert working_days_notice_between(date(2027, 1, 8), date(2027, 1, 12), office="Visakhapatnam") == 2


def test_policy_conflict_detection():
    assert detect_policy_rule_conflicts(["Permanent full-time employees receive 18 days of earned leave (EL)."]) == []
    conflicts = detect_policy_rule_conflicts(["Permanent full-time employees receive 24 days of earned leave (EL)."])
    assert len(conflicts) == 1


def test_eligibility_routing_and_verification_bypass():
    assert route_decision({"query_type": "eligibility_needed", "need_retrieval": True, "need_tools": True}) == "eligibility_path"
    assert verify_answer_function({"eligibility_result": {"eligibility_status": "eligible"}, "verification": ""}) == "verified"


# ---------------------------------------------------------------------------
# Multi-tool MCP + Eligibility DB integration tests
# ---------------------------------------------------------------------------


@pytest.fixture
async def asterbridge(schema):
    from db.bootstrap import seed_asterbridge_data
    from db.user_repository import get_user_by_employee_id

    await seed_asterbridge_data("SeedPass123!")

    class Org:
        pass

    o = Org()
    o.e1001 = await get_user_by_employee_id("E1001")
    o.e1002 = await get_user_by_employee_id("E1002")
    o.e1004 = await get_user_by_employee_id("E1004")
    o.e1005 = await get_user_by_employee_id("E1005")
    o.e1006 = await get_user_by_employee_id("E1006")
    o.e2001 = await get_user_by_employee_id("E2001")
    o.e2002 = await get_user_by_employee_id("E2002")
    return o


@needs_db
async def test_multitool_execution_dedup_limit_partial_failure_and_deps(asterbridge):
    # 1. Independent concurrent execution + duplicate removal
    calls = [
        PlannedToolCall(tool_name="get_employee_profile", arguments={}),
        PlannedToolCall(tool_name="get_leave_balance", arguments={"leave_type": "EL"}),
        PlannedToolCall(tool_name="get_leave_balance", arguments={"leave_type": "EL"}),  # duplicate
        PlannedToolCall(tool_name="get_leave_requests", arguments={"status": "pending"}, depends_on_previous=True),
    ]
    env = await mcp_client.execute_plan(calls, _actor(asterbridge.e1001))
    assert env["result"]["multi_tool"] is True
    assert env["result"]["count"] == 3
    names = [c["tool_name"] for c in env["tool_calls"]]
    assert names == ["get_employee_profile", "get_leave_balance", "get_leave_requests"]
    assert all(c["ok"] for c in env["tool_calls"])

    # 2. Max tool-call cap (5) & multi-tool read-only enforcement (write tools stripped)
    many = [
        PlannedToolCall(tool_name="get_employee_profile", arguments={}),
        PlannedToolCall(tool_name="get_leave_balance", arguments={"leave_type": "EL"}),
        PlannedToolCall(tool_name="get_leave_balance", arguments={"leave_type": "SL"}),
        PlannedToolCall(tool_name="get_leave_balance", arguments={"leave_type": "CL"}),
        PlannedToolCall(tool_name="get_leave_requests", arguments={}),
        PlannedToolCall(tool_name="get_manager_details", arguments={}),  # 6th -> capped at 5
        PlannedToolCall(tool_name="assign_task", arguments={"title": "Blocked"}),  # write -> stripped
    ]
    capped = await mcp_client.execute_plan(many, _actor(asterbridge.e1001))
    assert len(capped["tool_calls"]) == 5
    assert all(c["tool_name"] != "assign_task" for c in capped["tool_calls"])

    # 3. Partial failure: authorized own balance succeeds while unauthorized Vikram lookup fails cleanly
    partial = await mcp_client.execute_plan(
        [
            PlannedToolCall(tool_name="get_leave_balance", arguments={"leave_type": "EL"}),
            PlannedToolCall(tool_name="get_leave_balance", arguments={"employee": "Vikram Shah"}),
        ],
        _actor(asterbridge.e1001),
    )
    assert partial["tool_calls"][0]["ok"] is True
    assert partial["tool_calls"][0]["result"]["balances"][0]["available_days"] == 6.0
    assert partial["tool_calls"][1]["ok"] is False
    assert partial["tool_calls"][1]["result"]["unauthorized"] is True


@needs_db
async def test_multitool_stem_fallback(asterbridge):
    env1 = await mcp_client._stem_route("Am I on probation, and how many earned leaves do I have?", _actor(asterbridge.e1001))
    assert {c["tool_name"] for c in env1["tool_calls"]} >= {"get_employee_profile", "get_leave_balance"}

    env2 = await mcp_client._stem_route("Show my pending tasks and earned leave balance", _actor(asterbridge.e1001))
    assert {c["tool_name"] for c in env2["tool_calls"]} >= {"query_tasks", "get_leave_balance"}


@needs_db
async def test_leave_eligibility_scenarios_and_readonly(asterbridge, people, monkeypatch):
    monkeypatch.setenv("REFERENCE_DATE", "2027-01-08")
    from app.config import get_settings
    from app.security import hash_password
    from db.eligibility_service import (
        evaluate_leave_eligibility,
        evaluate_probation_eligibility,
        evaluate_wfh_eligibility,
    )
    from db.models import LeaveBalance, LeaveRequest
    from db.session import get_session
    from db.user_repository import create_user

    get_settings.cache_clear()
    try:
        async with get_session() as session:
            bal_before = (await session.execute(select(func.count()).select_from(LeaveBalance))).scalar_one()
            req_before = (await session.execute(select(func.count()).select_from(LeaveRequest))).scalar_one()

        docs_hr01 = [LCDocument(page_content="18 days of earned leave (EL)", metadata={"document_id": "HR-01", "title": "Leave Policy", "section_id": "1.1", "page": 1})]

        # T24: E1001 asking 7 days EL -> not_eligible (6 available < 7)
        t24 = await evaluate_leave_eligibility(_actor(asterbridge.e1001), leave_type="EL", requested_days=7.0, retrieved_docs=docs_hr01)
        assert t24["eligibility_status"] == "not_eligible"
        assert t24["available_days"] == 6.0
        assert t24["required_approvers"] == ["manager", "dept_hr"]

        # Sufficient balance (3 days EL) without dates -> insufficient_information (asks for dates)
        nodates = await evaluate_leave_eligibility(_actor(asterbridge.e1001), leave_type="EL", requested_days=3.0, retrieved_docs=docs_hr01)
        assert nodates["eligibility_status"] == "insufficient_information"
        assert nodates["available_days"] == 6.0
        assert nodates["missing_information"]

        # Complete date-specific eligible request: Jan 25 to Jan 27, 2027 (Jan 26 is Republic Day -> 2 working days, >2 wd notice, no overlap)
        ok_req = await evaluate_leave_eligibility(
            _actor(asterbridge.e1001),
            leave_type="EL",
            start_date="2027-01-25",
            end_date="2027-01-27",
            retrieved_docs=docs_hr01,
        )
        assert ok_req["eligibility_status"] == "eligible"
        assert ok_req["requested_working_days"] == 2.0
        assert ok_req["working_days_breakdown"]["excluded_holidays"][0]["date"] == "2027-01-26"
        assert ok_req["required_approvers"] == ["manager"]

        # Overlapping request (Jan 20-21 overlaps LV-27001) -> not_eligible
        overlap = await evaluate_leave_eligibility(
            _actor(asterbridge.e1001),
            leave_type="EL",
            start_date="2027-01-20",
            end_date="2027-01-21",
        )
        assert overlap["eligibility_status"] == "not_eligible"
        assert any("LV-27001" in r for r in overlap["failed_reasons"])

        # Notice period failure (Jan 11-13 = 3 days EL with only 1 wd notice from Jan 8; needs 5 wd)
        short_notice = await evaluate_leave_eligibility(
            _actor(asterbridge.e1001),
            leave_type="EL",
            start_date="2027-01-11",
            end_date="2027-01-13",
        )
        assert short_notice["eligibility_status"] == "not_eligible"
        assert any("advance notice" in r.lower() for r in short_notice["failed_reasons"])

        # Casual leave > 2 consecutive days -> not_eligible
        cl3 = await evaluate_leave_eligibility(_actor(asterbridge.e1001), leave_type="CL", requested_days=3.0)
        assert cl3["eligibility_status"] == "not_eligible"
        assert any("2 consecutive" in r for r in cl3["failed_reasons"])

        # Vikram (E1002, probation, 1.5 EL): 5 days EL -> not_eligible (insufficient balance), 1.5 days EL on valid dates -> conditionally_eligible (probation note)
        v5 = await evaluate_leave_eligibility(_actor(asterbridge.e1002), leave_type="EL", requested_days=5.0)
        assert v5["eligibility_status"] == "not_eligible"
        assert v5["available_days"] == 1.5
        assert v5["probation_status"] == "on_probation"

        v15 = await evaluate_leave_eligibility(
            _actor(asterbridge.e1002),
            leave_type="EL",
            requested_days=1.5,
            start_date="2027-01-18",
            end_date="2027-01-19",
        )
        assert v15["eligibility_status"] in ("eligible", "conditionally_eligible")
        assert v15["requested_working_days"] == 1.5

        # Intern (E1006): EL -> not_eligible; 1 day CL -> eligible/conditionally_eligible
        intern_el = await evaluate_leave_eligibility(_actor(asterbridge.e1006), leave_type="EL", requested_days=1.0)
        assert intern_el["eligibility_status"] == "not_eligible"
        intern_cl = await evaluate_leave_eligibility(
            _actor(asterbridge.e1006),
            leave_type="CL",
            start_date="2027-01-18",
            end_date="2027-01-18",
        )
        assert intern_cl["eligibility_status"] == "eligible"

        # WFH checks (T25 Vikram probation -> not_eligible; T30 Rohan non-remote -> not_eligible; E1001 -> conditionally_eligible missing weekly usage)
        wfh_v = await evaluate_wfh_eligibility(_actor(asterbridge.e1002))
        assert wfh_v["eligibility_status"] == "not_eligible"
        wfh_r = await evaluate_wfh_eligibility(_actor(asterbridge.e1004))
        assert wfh_r["eligibility_status"] == "not_eligible"
        wfh_a = await evaluate_wfh_eligibility(_actor(asterbridge.e1001))
        assert wfh_a["eligibility_status"] == "conditionally_eligible"
        assert wfh_a["missing_information"]

        # Probation benefit check (E1002 learning allowance -> not_eligible; medical insurance -> eligible)
        prob_learn = await evaluate_probation_eligibility(_actor(asterbridge.e1002), topic="learning allowance")
        assert prob_learn["eligibility_status"] == "not_eligible"
        prob_ins = await evaluate_probation_eligibility(_actor(asterbridge.e1002), topic="health insurance")
        assert prob_ins["eligibility_status"] == "eligible"

        # Pending onboarding user -> insufficient_information
        pending = await create_user(
            name=f"PendElig {people.tag}",
            email=f"pendelig.{people.tag}@test.io",
            password_hash=hash_password("Pass123!"),
            role="employee",
            department="Engineering",
        )
        pend_res = await evaluate_leave_eligibility(_actor(pending), leave_type="EL", requested_days=1.0)
        assert pend_res["eligibility_status"] == "insufficient_information"

        # Unauthorized: E1001 cannot check Vikram; E2001 manager cannot check E1005 (reports to E2003)
        unauth_emp = await evaluate_leave_eligibility(_actor(asterbridge.e1001), leave_type="EL", requested_days=5.0, target_employee="Vikram Shah")
        assert unauth_emp["eligibility_status"] == "unauthorized"
        unauth_mgr = await evaluate_leave_eligibility(_actor(asterbridge.e2001), leave_type="EL", requested_days=1.0, target_employee="Kavya Menon")
        assert unauth_mgr["eligibility_status"] == "unauthorized"

        # Read-only guarantee: DB counts unchanged
        async with get_session() as session:
            assert (await session.execute(select(func.count()).select_from(LeaveBalance))).scalar_one() == bal_before
            assert (await session.execute(select(func.count()).select_from(LeaveRequest))).scalar_one() == req_before
    finally:
        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_upgraded_rag_recall_all_17_cases(schema):
    from ingestion.pdf_ingestor import ingest_knowledge_base_directory
    from db.vector_repository import search_documents

    await ingest_knowledge_base_directory()
    cases = [
        c
        for c in json.loads(Path("intellihr_data/evaluation/rag_mcp_test_cases.json").read_text(encoding="utf-8"))
        if c["expected_route"] == "RAG"
    ]
    for c in cases:
        hits = await search_documents(c["question"], k=6)
        refs = [f"{h.metadata.get('document_id')} §{h.metadata.get('section_id')}" for h in hits]
        for exp in c["expected_evidence"]:
            assert exp in refs, f"{c['test_id']} missed {exp}; got {refs}"
