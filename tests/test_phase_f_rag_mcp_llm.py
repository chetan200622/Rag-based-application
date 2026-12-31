"""Phase F automated tests: HR-01/HR-11 RAG updates, 4-role MCP tools & RBAC,
leave workflow safety under retries, LLM dual-model fallback, and token optimizations.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.config import settings
from app.main import app
from app.security import create_access_token, hash_password
from core.leave_policy import LEAVE_POLICY_RULES, calculate_working_days
from core.llm import (
    LLMUnavailableError,
    begin_llm_trace,
    classify_llm_error,
    end_llm_trace,
    invoke_llm,
    invoke_llm_structured,
)
from db.department_repository import create_department
from db.models import Document, LeaveBalance, Notification
from db.session import get_session
from db.user_repository import create_user
from db.vector_repository import list_sources, search_documents
from graph import nodes
from graph.workflow import get_app
from mcp_server.client import PlannedToolCall, mcp_client
from tests.conftest import needs_db


def _actor(u) -> dict:
    return {"id": u.id, "employee_id": u.employee_id, "name": u.name, "role": u.role}


def _next_weekdays(count_days_ahead: int = 21) -> date:
    d = date.today() + timedelta(days=count_days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


# ---------------------------------------------------------------------------
# 1. Pure Unit Tests: LLM Error Classification, Fallback & Trace Safety
# ---------------------------------------------------------------------------


def test_llm_error_classification_rules():
    assert classify_llm_error(RuntimeError("Error code: 401 - invalid_api_key")) == "auth"
    assert classify_llm_error(RuntimeError("Error code: 400 - invalid_request_error")) == "bad_request"
    assert classify_llm_error(RuntimeError("429 Too Many Requests: tokens per day (TPD) limit reached")) == "daily_quota"
    assert classify_llm_error(RuntimeError("Error code: 429 - rate_limit_exceeded")) == "rate_limit"
    assert classify_llm_error(RuntimeError("json_validate_failed: Failed to validate JSON")) == "json"
    assert classify_llm_error(RuntimeError("503 Service Unavailable timed out")) == "transient"


async def test_llm_429_triggers_fallback_and_trace_without_secrets(monkeypatch):
    monkeypatch.setattr(settings, "groq_primary_model", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "groq_fallback_model", "openai/gpt-oss-20b")
    calls = []

    class FakeLLM:
        def __init__(self, model: str):
            self.model = model
            self.temperature = 0.0

        def with_structured_output(self, schema, method="json_mode"):
            return self

        async def ainvoke(self, messages):
            calls.append(self.model)
            if self.model == settings.primary_llm_model:
                raise RuntimeError("Error code: 429 - rate_limit_exceeded")
            return SimpleNamespace(
                content="Fallback response ok",
                usage_metadata={"input_tokens": 18, "output_tokens": 7},
            )

    monkeypatch.setattr("core.llm.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("core.llm.get_llm", lambda temperature=0.0, model=None: FakeLLM(model or settings.primary_llm_model))

    trace, tok = begin_llm_trace()
    try:
        out = await invoke_llm([("user", "ping")])
    finally:
        end_llm_trace(tok)

    assert out.content == "Fallback response ok"
    assert calls[0] == settings.primary_llm_model
    assert settings.fallback_llm_model in calls
    assert trace["fallback_used"] is True
    assert trace["fallback_reason"] == "rate_limit"
    assert settings.fallback_llm_model in trace["models_used"]
    assert trace["input_tokens"] == 18 and trace["output_tokens"] == 7
    if settings.groq_api_key:
        assert settings.groq_api_key not in str(trace)


async def test_daily_quota_skips_repeat_primary_retries(monkeypatch):
    monkeypatch.setattr(settings, "groq_primary_model", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "groq_fallback_model", "openai/gpt-oss-20b")
    calls = []

    class FakeLLM:
        def __init__(self, model: str):
            self.model = model
            self.temperature = 0.0

        async def ainvoke(self, messages):
            calls.append(self.model)
            if self.model == settings.primary_llm_model:
                raise RuntimeError("429: Daily limit (TPD / RPD) quota exceeded")
            return SimpleNamespace(content="20B fallback OK", usage_metadata={})

    monkeypatch.setattr("core.llm.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("core.llm.get_llm", lambda temperature=0.0, model=None: FakeLLM(model or settings.primary_llm_model))

    out = await invoke_llm([("user", "ping")], max_attempts_primary=3)
    assert out.content == "20B fallback OK"
    assert calls.count(settings.primary_llm_model) == 1
    assert calls.count(settings.fallback_llm_model) == 1


async def test_auth_failure_does_not_fallback(monkeypatch):
    calls = []

    class FakeLLM:
        def __init__(self, model: str):
            self.model = model

        async def ainvoke(self, messages):
            calls.append(self.model)
            raise RuntimeError("Error code: 401 - Invalid API key provided")

    monkeypatch.setattr("core.llm.get_llm", lambda temperature=0.0, model=None: FakeLLM(model or settings.primary_llm_model))

    with pytest.raises(RuntimeError, match="401"):
        await invoke_llm([("user", "ping")])
    assert calls == [settings.primary_llm_model]


async def test_both_models_unavailable_raises_clean_error(monkeypatch):
    class AlwaysFailLLM:
        def __init__(self, model: str):
            self.model = model

        async def ainvoke(self, messages):
            raise RuntimeError("503 Service Unavailable")

    monkeypatch.setattr("core.llm.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("core.llm.get_llm", lambda temperature=0.0, model=None: AlwaysFailLLM(model or settings.primary_llm_model))

    with pytest.raises(LLMUnavailableError) as exc_info:
        await invoke_llm([("user", "ping")])
    assert "unavailable" in str(exc_info.value).lower()


async def test_structured_fallback_and_greeting_zero_llm_calls(monkeypatch):
    monkeypatch.setattr(settings, "groq_primary_model", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "groq_fallback_model", "openai/gpt-oss-20b")
    calls = []

    class FakeStructLLM:
        def __init__(self, model: str):
            self.model = model

        def with_structured_output(self, schema, method="json_mode"):
            return self

        async def ainvoke(self, messages):
            calls.append(self.model)
            if self.model == settings.primary_llm_model:
                raise RuntimeError("429: daily limit reached")
            return nodes.BatchRelevanceDecision(relevant_indices=[0])

    monkeypatch.setattr("core.llm.get_llm", lambda temperature=0.0, model=None: FakeStructLLM(model or settings.primary_llm_model))
    res = await invoke_llm_structured(nodes.BatchRelevanceDecision, [("user", "grade")])
    assert res.relevant_indices == [0]
    assert calls == [settings.primary_llm_model, settings.fallback_llm_model]

    # Simple greetings take 0 LLM calls end-to-end across classify_query + generate_direct
    monkeypatch.setattr("graph.nodes.invoke_llm", AsyncMock(side_effect=AssertionError("Greeting must not call LLM")))
    monkeypatch.setattr("graph.nodes.invoke_llm_structured", AsyncMock(side_effect=AssertionError("Greeting must not call LLM")))

    cls = await nodes.classify_query({"question": "Hello IntelliHR!", "user": {"name": "Asha Rao", "role": "employee"}})
    assert cls["query_type"] == "general_knowledge"
    assert cls["need_retrieval"] is False and cls["need_tools"] is False
    ans = await nodes.generate_direct({"question": "Hello IntelliHR!", "user": {"name": "Asha Rao", "role": "employee"}})
    assert "Hello Asha" in ans["final_answer"]


# ---------------------------------------------------------------------------
# 2. RAG Knowledge Base Tests on ekc_test
# ---------------------------------------------------------------------------


@needs_db
async def test_rag_kb_preservation_hr01_hr11_updates_and_no_stale_clauses(schema):
    srcs = await list_sources()
    by_id = {s["document_id"]: s for s in srcs}
    assert len(by_id) == 12
    assert sum(s["chunks"] for s in srcs) == 126

    # Unrelated policies stay untouched at v1.0
    for pid in ("HR-02", "HR-03", "HR-04", "HR-05", "HR-07", "HR-08", "HR-09", "HR-10", "HR-12"):
        assert by_id[pid]["version"] == "1.0", f"{pid} unexpectedly modified"
    assert by_id["HR-01"]["version"] == "1.1"
    assert by_id["HR-06"]["version"] == "1.1"
    assert by_id["HR-11"]["version"] == "1.2"

    # Old conflicting clauses must not exist in vector DB
    async with get_session() as s:
        stale_hits = (
            await s.execute(
                select(Document).where(
                    Document.content.ilike("%HR is a second approver where explicitly required%")
                )
            )
        ).scalars().all()
    assert stale_hits == [], "Stale HR-01 approval clause still present in DB"

    # Updated 4-role approval hierarchy retrievable in HR-01 & HR-11
    h1 = await search_documents("Who approves leave for Manager and Department HR and HR Admin?", k=6)
    joined_1 = "\n".join(d.page_content for d in h1)
    assert "Department HR" in joined_1
    assert "HR Admin" in joined_1
    assert "Record My Leave" in joined_1
    assert any(d.metadata.get("document_id") in ("HR-01", "HR-11") for d in h1)

    # Entitlements, holidays & WFH rules preserved
    assert LEAVE_POLICY_RULES["permanent"]["EL"]["annual_entitlement"] == 18.0
    assert LEAVE_POLICY_RULES["wfh"]["max_routine_days_per_week"] == 2
    vzg = calculate_working_days(date(2027, 1, 14), date(2027, 1, 18), office="Visakhapatnam")
    assert vzg["working_days"] == 2.0

    h_wfh = await search_documents("Is a probation employee allowed routine work from home?", k=4)
    assert any(d.metadata.get("document_id") == "HR-02" for d in h_wfh)
    h_ent = await search_documents("How many annual earned sick and casual leave days do permanent employees get?", k=4)
    assert any("18 days of earned leave" in d.page_content for d in h_ent)


@needs_db
async def test_rag_policy_generation_irrelevance_guard_and_citations(schema, monkeypatch):
    # Test unavailable / irrelevant policy question never fabricates rules
    monkeypatch.setattr(
        "graph.nodes.invoke_llm_structured",
        AsyncMock(return_value=nodes.BatchRelevanceDecision(relevant_indices=[])),
    )
    rel = await nodes.is_relevant(
        {
            "question": "What is the free cafeteria pizza schedule?",
            "rag_docs": await search_documents("What is the free cafeteria pizza schedule?", k=3),
        }
    )
    assert rel["relevant_docs"] == []
    gen = await nodes.generate_from_context({"question": "What is the free cafeteria pizza schedule?", "relevant_docs": []})
    assert "could not find information" in gen["final_answer"].lower()


# ---------------------------------------------------------------------------
# 3. 4-Role MCP Tools, Auth Isolation, Write Guards & Double-Execution Safety
# ---------------------------------------------------------------------------


@needs_db
async def test_mcp_4_role_tools_authorization_and_security(schema):
    tag = uuid.uuid4().hex[:6]
    pw = hash_password("PhaseFPass123!")

    adm = await create_user(
        name=f"Adm {tag}", email=f"adm.{tag}@t.io", password_hash=pw,
        role="hr_admin", department="Administration", employee_id=f"FA{tag[:4].upper()}",
        joining_date=date(2022, 1, 1), employment_status="confirmed", probation_status="not_applicable",
    )
    hr_eng = await create_user(
        name=f"HREng {tag}", email=f"hre.{tag}@t.io", password_hash=pw,
        role="dept_hr", department="Engineering", employee_id=f"FHE{tag[:4].upper()}",
        joining_date=date(2023, 1, 1), employment_status="confirmed", probation_status="completed",
    )
    hr_fin = await create_user(
        name=f"HRFin {tag}", email=f"hrf.{tag}@t.io", password_hash=pw,
        role="dept_hr", department="Finance", employee_id=f"FHF{tag[:4].upper()}",
        joining_date=date(2023, 1, 1), employment_status="confirmed", probation_status="completed",
    )
    d_eng = await create_department(adm, code=f"PE{tag[:3].upper()}", name=f"Eng {tag}", hr_user_id=hr_eng.id)
    d_fin = await create_department(adm, code=f"PF{tag[:3].upper()}", name=f"Fin {tag}", hr_user_id=hr_fin.id)

    mgr1 = await create_user(
        name=f"Mgr1 {tag}", email=f"m1.{tag}@t.io", password_hash=pw,
        role="manager", department=d_eng["name"], department_id=d_eng["id"], employee_id=f"FM1{tag[:4].upper()}",
        joining_date=date(2023, 6, 1), employment_status="confirmed", probation_status="completed",
    )
    emp1 = await create_user(
        name=f"Emp1 {tag}", email=f"e1.{tag}@t.io", password_hash=pw,
        role="employee", department=d_eng["name"], department_id=d_eng["id"], manager_id=mgr1.employee_id,
        employee_id=f"FE1{tag[:4].upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed",
    )
    emp_fin = await create_user(
        name=f"EmpFin {tag}", email=f"ef.{tag}@t.io", password_hash=pw,
        role="employee", department=d_fin["name"], department_id=d_fin["id"], manager_id=None,
        employee_id=f"FEF{tag[:4].upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed",
    )

    yr = _next_weekdays(30).year
    async with get_session() as s:
        for eid in (emp1.employee_id, emp_fin.employee_id, mgr1.employee_id, hr_eng.employee_id, adm.employee_id):
            s.add(LeaveBalance(
                employee_id=eid, leave_type="EL", leave_year=yr,
                allocated_days=12.0, used_days=0.0, remaining_days=12.0, reserved_days=0.0,
            ))

    # Tool catalog includes new Phase F tools & hides actor_id/confirmation_id
    mcp_client._tool_catalog = None
    catalog = await mcp_client._load_tool_catalog()
    names = {t["name"] for t in catalog}
    assert {"get_departments", "get_notifications"} <= names
    assert mcp_client._prepare_calls(
        [PlannedToolCall(tool_name="approve_leave", arguments={"request_id": "LV-1"})],
        names,
    ) == []

    # Employee reads own balance & departments & notifications; denied another employee's balance & team members
    own_bal = (await mcp_client.call_tool("get_leave_balance", _actor(emp1), leave_type="EL"))["result"]
    assert own_bal["balances"][0]["available_days"] == 12.0
    other_bal = (await mcp_client.call_tool("get_leave_balance", _actor(emp1), employee=emp_fin.employee_id))["result"]
    assert other_bal.get("unauthorized") is True
    emp_team = (await mcp_client.call_tool("get_team_members", _actor(emp1)))["result"]
    assert emp_team.get("unauthorized") is True
    emp_depts = (await mcp_client.call_tool("get_departments", _actor(emp1)))["result"]
    assert [d["id"] for d in emp_depts["departments"]] == [d_eng["id"]]

    # Manager reads direct reports only; denied unrelated Fin employee
    mgr_team = (await mcp_client.call_tool("get_team_members", _actor(mgr1)))["result"]
    assert {m["employee_id"] for m in mgr_team["team_members"]} == {emp1.employee_id}
    mgr_cross = (await mcp_client.call_tool("get_leave_balance", _actor(mgr1), employee=emp_fin.employee_id))["result"]
    assert mgr_cross.get("unauthorized") is True

    # Dept HR isolated to assigned dept
    hr_depts = (await mcp_client.call_tool("get_departments", _actor(hr_eng)))["result"]
    assert [d["id"] for d in hr_depts["departments"]] == [d_eng["id"]]
    hr_cross = (await mcp_client.call_tool("get_team_members", _actor(hr_eng), department=d_fin["name"]))["result"]
    assert hr_cross.get("unauthorized") is True

    # HR Admin sees both departments org-wide
    adm_depts = (await mcp_client.call_tool("get_departments", _actor(adm)))["result"]
    adm_dept_ids = {d["id"] for d in adm_depts["departments"]}
    assert {d_eng["id"], d_fin["id"]} <= adm_dept_ids

    # Forged role/actor spoofing rejected: caller identity always derives from session actor
    spoofed = (await mcp_client.call_tool(
        "get_leave_balance",
        _actor(emp1),
        employee=emp_fin.employee_id,
        actor_id=adm.id,  # forged! must be overwritten by emp1.id
    ))["result"]
    assert spoofed.get("unauthorized") is True


@needs_db
async def test_leave_workflow_confirmation_idempotency_and_notification_safety(schema, monkeypatch):
    tag = uuid.uuid4().hex[:6]
    pw = hash_password("PhaseFPass123!")

    adm = await create_user(
        name=f"AdmW {tag}", email=f"admw.{tag}@t.io", password_hash=pw,
        role="hr_admin", department="Administration", employee_id=f"WA{tag[:4].upper()}",
        joining_date=date(2022, 1, 1), employment_status="confirmed", probation_status="not_applicable",
    )
    hr_eng = await create_user(
        name=f"HRW {tag}", email=f"hrw.{tag}@t.io", password_hash=pw,
        role="dept_hr", department="Engineering", employee_id=f"WH{tag[:4].upper()}",
        joining_date=date(2023, 1, 1), employment_status="confirmed", probation_status="completed",
    )
    d_eng = await create_department(adm, code=f"WE{tag[:3].upper()}", name=f"WEng {tag}", hr_user_id=hr_eng.id)
    mgr = await create_user(
        name=f"MgrW {tag}", email=f"mw.{tag}@t.io", password_hash=pw,
        role="manager", department=d_eng["name"], department_id=d_eng["id"], employee_id=f"WM{tag[:4].upper()}",
        joining_date=date(2023, 6, 1), employment_status="confirmed", probation_status="completed",
    )
    emp = await create_user(
        name=f"EmpW {tag}", email=f"ew.{tag}@t.io", password_hash=pw,
        role="employee", department=d_eng["name"], department_id=d_eng["id"], manager_id=mgr.employee_id,
        employee_id=f"WEP{tag[:4].upper()}", joining_date=date(2024, 1, 10),
        employment_status="confirmed", probation_status="completed",
    )

    d_start = _next_weekdays(25)
    async with get_session() as s:
        s.add(LeaveBalance(
            employee_id=emp.employee_id, leave_type="EL", leave_year=d_start.year,
            allocated_days=12.0, used_days=0.0, remaining_days=12.0, reserved_days=0.0,
        ))

    # 1. Natural-language prepare via leave_action_node does NOT write until confirmed
    tid = str(uuid.uuid4())
    from db.thread_repository import create_thread
    tid = await create_thread(f"Apply leave {tag}", emp.id)

    prep_out = await nodes.leave_action_node({
        "question": f"Apply 1 day EL on {d_start.isoformat()}",
        "thread_id": tid,
        "user": _actor(emp),
        "leave_action_params": {
            "mode": "prepare", "action_type": "apply_leave",
            "leave_type": "EL", "start_date": d_start.isoformat(), "end_date": d_start.isoformat(),
            "requested_days": 1.0, "reason": "Rest",
        },
    })
    assert prep_out["verification"] == "CONFIRMATION_PENDING"
    pend = prep_out["tool_results"]["pending_confirmation"]
    cid = pend["confirmation_id"]
    bal_before = (await mcp_client.call_tool("get_leave_balance", _actor(emp), leave_type="EL"))["result"]["balances"][0]
    assert bal_before["reserved_days"] == 0.0

    # 2. Confirm execution -> runs exactly once
    cls_conf = await nodes.classify_query({"question": "Yes, confirm", "thread_id": tid, "user": _actor(emp)})
    assert cls_conf["leave_action_params"]["mode"] == "confirm"
    exec_out = await nodes.leave_action_node({
        "question": "Yes, confirm",
        "thread_id": tid,
        "user": _actor(emp),
        "leave_action_params": cls_conf["leave_action_params"],
    })
    assert exec_out["verification"] == "ACTION_GROUNDED"
    req_id = exec_out["tool_results"]["result"]["request"]["request_id"]

    # 3. Duplicate confirmation replay (simulating retry/double confirm) must NOT re-execute
    cls_dup = await nodes.classify_query({"question": "Yes, confirm", "thread_id": tid, "user": _actor(emp)})
    assert cls_dup["leave_action_params"]["mode"] == "duplicate_confirm"
    dup_out = await nodes.leave_action_node({
        "question": "Yes, confirm",
        "thread_id": tid,
        "user": _actor(emp),
        "leave_action_params": cls_dup["leave_action_params"],
    })
    assert dup_out["verification"] == "ACTION_DENIED"
    bal_after = (await mcp_client.call_tool("get_leave_balance", _actor(emp), leave_type="EL"))["result"]["balances"][0]
    assert bal_after["reserved_days"] == 1.0  # deducted/reserved ONCE only

    # Direct MCP replay with same confirmation_id also rejected
    mcp_replay = (await mcp_client.call_tool(
        "apply_leave", _actor(emp),
        leave_type="EL", start_date=d_start.isoformat(), end_date=d_start.isoformat(),
        working_days=1.0, reason="Rest", confirmation_id=cid,
    ))["result"]
    assert "error" in mcp_replay

    # Manager notified via MCP get_notifications exactly once for this request
    notifs = (await mcp_client.call_tool("get_notifications", _actor(mgr), unread_only=True))["result"]
    matching_n = [n for n in notifs["items"] if n.get("reference_id") == req_id]
    assert len(matching_n) == 1

    # HR Admin cannot bypass Manager stage on employee normal leave
    from db.leave_workflow_service import prepare_leave_decision
    bypass = await prepare_leave_decision(adm.id, action="approve_leave", request_id=req_id)
    assert bypass["ok"] is False

    # Self-approval prevented
    self_app = await prepare_leave_decision(emp.id, action="approve_leave", request_id=req_id)
    assert self_app["ok"] is False

    # Assigned manager approves via prepare -> confirm -> balance debited cleanly once
    mgr_tid = await create_thread(f"Approve {req_id}", mgr.id)
    mgr_prep = await nodes.leave_action_node({
        "question": f"Approve {req_id}",
        "thread_id": mgr_tid,
        "user": _actor(mgr),
        "leave_action_params": {"mode": "prepare", "action_type": "approve_leave", "request_id": req_id, "reason": "OK"},
    })
    assert mgr_prep["verification"] == "CONFIRMATION_PENDING"
    mgr_cls = await nodes.classify_query({"question": "confirm", "thread_id": mgr_tid, "user": _actor(mgr)})
    mgr_exec = await nodes.leave_action_node({
        "question": "confirm", "thread_id": mgr_tid, "user": _actor(mgr),
        "leave_action_params": mgr_cls["leave_action_params"],
    })
    assert mgr_exec["verification"] == "ACTION_GROUNDED"
    assert mgr_exec["tool_results"]["result"]["request"]["status"] == "approved"

    bal_final = (await mcp_client.call_tool("get_leave_balance", _actor(emp), leave_type="EL"))["result"]["balances"][0]
    assert bal_final["remaining_days"] == 11.0
    assert bal_final["reserved_days"] == 0.0


@needs_db
async def test_chat_endpoint_records_llm_unavailable_cleanly(schema, monkeypatch):
    tag = uuid.uuid4().hex[:6]
    u = await create_user(
        name=f"ChatU {tag}", email=f"chatu.{tag}@t.io", password_hash=hash_password("ChatPass123!"),
        role="employee", department="General", employee_id=f"CU{tag[:4].upper()}",
        joining_date=date(2024, 1, 1), employment_status="confirmed", probation_status="completed",
    )
    tok = create_access_token(u)

    monkeypatch.setattr(
        "graph.nodes.invoke_llm_structured",
        AsyncMock(side_effect=LLMUnavailableError("Both primary and fallback AI models are currently unavailable.", status_code=503)),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/chat",
            headers={"Authorization": f"Bearer {tok}"},
            json={"question": "What is the leave policy?"},
        )
    assert res.status_code == 503
    assert "unavailable" in res.json()["detail"].lower()
    if settings.groq_api_key:
        assert settings.groq_api_key not in res.text
