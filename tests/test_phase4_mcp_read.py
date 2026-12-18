"""Phase 4 tests: MCP read tools, RBAC authorization, validation, follow-ups, and read-only safety."""
from datetime import date

import pytest

from graph.routing import verify_answer_function
from mcp_server.client import mcp_client
from tests.conftest import needs_db


def _actor(user):
    return {"id": user.id, "employee_id": user.employee_id, "name": user.name, "role": user.role}


# ---------------------------------------------------------------------------
# Pure unit / catalog tests
# ---------------------------------------------------------------------------


async def test_mcp_tool_discovery_and_hidden_actor_id():
    mcp_client._tool_catalog = None
    catalog = await mcp_client._load_tool_catalog()
    by_name = {t["name"]: t for t in catalog}

    expected = {
        "get_employee_profile",
        "get_leave_balance",
        "get_leave_requests",
        "get_manager_details",
        "get_team_members",
        "get_team_leave_requests",
        "assign_task",
        "query_tasks",
        "update_task",
        "list_employees",
        "web_search",
    }
    assert expected <= set(by_name.keys())
    for name in expected - {"web_search"}:
        assert "actor_id" not in by_name[name]["params"]


def test_tool_path_with_context_does_not_jump_to_rag():
    state = {
        "tool_used": "get_leave_balance",
        "need_retrieval": False,
        "final_context": '{"balances": []}',
        "verification": "NO",
        "retry_count": 0,
    }
    assert verify_answer_function(state) == "verified"


def test_argument_validation_strips_actor_id_and_coerces_types():
    mcp_client._tool_catalog = None
    mcp_client._tool_schemas = {
        "get_leave_balance": {
            "employee": {"type": "string"},
            "leave_type": {"type": "string"},
            "leave_year": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        }
    }
    cleaned = mcp_client._validate_arguments(
        "get_leave_balance",
        {"actor_id": "forged-id", "leave_type": "EL", "leave_year": "2027", "unknown": "x"},
    )
    assert cleaned == {"leave_type": "EL", "leave_year": 2027}


# ---------------------------------------------------------------------------
# Database & FastMCP integration tests (Asterbridge seed + RBAC)
# ---------------------------------------------------------------------------


@pytest.fixture
async def asterbridge(schema):
    from db.bootstrap import seed_asterbridge_data
    from db.user_repository import get_user_by_employee_id

    await seed_asterbridge_data("SeedPass123!")

    class Org:
        pass

    o = Org()
    o.e1001 = await get_user_by_employee_id("E1001")  # Ananya Rao (employee, confirmed, mgr E2001)
    o.e1002 = await get_user_by_employee_id("E1002")  # Vikram Shah (employee, probation, mgr E2001)
    o.e1003 = await get_user_by_employee_id("E1003")  # Meera Nair (employee, confirmed, mgr E2002)
    o.e1004 = await get_user_by_employee_id("E1004")  # Rohan Das (employee, confirmed, mgr E2001)
    o.e1005 = await get_user_by_employee_id("E1005")  # Kavya Menon (employee, confirmed, mgr E2003)
    o.e1006 = await get_user_by_employee_id("E1006")  # Arjun Sen (intern, mgr E2001)
    o.e2001 = await get_user_by_employee_id("E2001")  # Neha Iyer (manager)
    o.e2002 = await get_user_by_employee_id("E2002")  # Sahil Verma (hr)
    o.e2003 = await get_user_by_employee_id("E2003")  # Divya Krishnan (manager)
    return o


@needs_db
async def test_employee_profile_and_peer_directory_privacy(asterbridge):
    # Own full profile
    res = await mcp_client.call_tool("get_employee_profile", _actor(asterbridge.e1001))
    emp = res["result"]["employee"]
    assert res["result"]["scope"] == "hr_profile"
    assert emp["employee_id"] == "E1001"
    assert emp["department"] == "Engineering"
    assert emp["office"] == "Visakhapatnam"
    assert emp["joining_date"] == "2024-06-10"
    assert emp["probation_status"] == "completed"
    assert emp["manager_name"] == "Neha Iyer"

    # Employee looking up a peer only gets public directory fields (no email/probation/joining_date)
    peer = await mcp_client.call_tool("get_employee_profile", _actor(asterbridge.e1001), employee="Vikram Shah")
    assert peer["result"]["scope"] == "public_directory_only"
    assert "joining_date" not in peer["result"]["employee"]
    assert "probation_status" not in peer["result"]["employee"]
    assert "email" not in peer["result"]["employee"]

    # list_employees hides email from ordinary employees
    lst = await mcp_client.call_tool("list_employees", _actor(asterbridge.e1001), office="Visakhapatnam")
    assert lst["result"]["count"] >= 3
    assert all("email" not in row for row in lst["result"]["employees"])


@needs_db
async def test_leave_balance_filters_precision_and_null_preservation(asterbridge, monkeypatch):
    monkeypatch.setenv("REFERENCE_DATE", "2027-01-08")
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        # E1001 EL: remaining=8, reserved=2, available=6, NULL allocated/used
        el = await mcp_client.call_tool("get_leave_balance", _actor(asterbridge.e1001), leave_type="EL")
        assert el["result"]["leave_year"] == 2027
        row = el["result"]["balances"][0]
        assert row["remaining_days"] == 8.0
        assert row["reserved_days"] == 2.0
        assert row["available_days"] == 6.0
        assert row["allocated_days"] is None
        assert row["used_days"] is None

        # E1002 EL half-day precision (1.5)
        v_el = await mcp_client.call_tool("get_leave_balance", _actor(asterbridge.e1002), leave_type="earned")
        assert v_el["result"]["balances"][0]["remaining_days"] == 1.5
        assert v_el["result"]["balances"][0]["available_days"] == 1.5

        # Missing year returns missing_record=True (not fabricated zeros)
        miss = await mcp_client.call_tool("get_leave_balance", _actor(asterbridge.e1001), leave_year=2025)
        assert miss["result"]["missing_record"] is True
        assert miss["result"]["balances"] == []
    finally:
        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_leave_requests_filters_and_manager_details(asterbridge):
    # Pending request LV-27001
    r1 = await mcp_client.call_tool("get_leave_requests", _actor(asterbridge.e1001), status="pending")
    assert r1["result"]["count"] == 1
    assert r1["result"]["requests"][0]["request_id"] == "LV-27001"
    assert r1["result"]["requests"][0]["working_days"] == 2.0

    # Rejected request LV-27003 with manager_remarks
    r3 = await mcp_client.call_tool("get_leave_requests", _actor(asterbridge.e1004), request_id="LV-27003")
    assert r3["result"]["count"] == 1
    assert r3["result"]["requests"][0]["status"] == "rejected"
    assert r3["result"]["requests"][0]["manager_remarks"] == "Coverage unavailable"

    # Manager details for E1001 -> Neha Iyer
    mgr = await mcp_client.call_tool("get_manager_details", _actor(asterbridge.e1001))
    assert mgr["result"]["assigned"] is True
    assert mgr["result"]["manager"]["manager_id"] == "E2001"
    assert mgr["result"]["manager"]["name"] == "Neha Iyer"
    assert "HR" in mgr["result"]["approval_note"]

    # Top-level manager with no assigned manager -> assigned=False (no guessing)
    no_mgr = await mcp_client.call_tool("get_manager_details", _actor(asterbridge.e2001))
    assert no_mgr["result"]["assigned"] is False
    assert no_mgr["result"]["manager"] is None


@needs_db
async def test_rbac_authorization_and_team_scope(asterbridge):
    # 1. Employee cannot view another employee's leave balance or requests
    denied_bal = await mcp_client.call_tool(
        "get_leave_balance", _actor(asterbridge.e1001), employee="Vikram Shah"
    )
    assert denied_bal["result"].get("unauthorized") is True

    denied_req = await mcp_client.call_tool(
        "get_leave_requests", _actor(asterbridge.e1001), request_id="LV-27003"
    )
    assert denied_req["result"].get("unauthorized") is True

    denied_team = await mcp_client.call_tool("get_team_members", _actor(asterbridge.e1001))
    assert denied_team["result"].get("unauthorized") is True

    denied_team_req = await mcp_client.call_tool("get_team_leave_requests", _actor(asterbridge.e1001))
    assert denied_team_req["result"].get("unauthorized") is True

    # 2. Manager (E2001 Neha) sees ONLY her direct reports (E1001, E1002, E1004, E1006)
    team = await mcp_client.call_tool("get_team_members", _actor(asterbridge.e2001))
    eids = {m["employee_id"] for m in team["result"]["team_members"]}
    assert eids == {"E1001", "E1002", "E1004", "E1006"}

    # Passing employee="me" (as LLMs sometimes emit for "Who reports to me?") still returns direct reports
    team_me = await mcp_client.call_tool("get_team_members", _actor(asterbridge.e2001), employee="me")
    assert {m["employee_id"] for m in team_me["result"]["team_members"]} == {"E1001", "E1002", "E1004", "E1006"}

    team_reqs = await mcp_client.call_tool("get_team_leave_requests", _actor(asterbridge.e2001), status="pending")
    assert [r["request_id"] for r in team_reqs["result"]["requests"]] == ["LV-27001"]

    # Manager E2001 CANNOT view unrelated employee E1005 (reports to E2003) or E1003 (reports to E2002)
    unrel_bal = await mcp_client.call_tool("get_leave_balance", _actor(asterbridge.e2001), employee="Kavya Menon")
    assert unrel_bal["result"].get("unauthorized") is True

    unrel_req = await mcp_client.call_tool("get_team_leave_requests", _actor(asterbridge.e2001), employee="Meera Nair")
    assert unrel_req["result"].get("unauthorized") is True

    # 3. HR (E2002 Sahil) can inspect any employee's balance & filter team
    hr_bal = await mcp_client.call_tool("get_leave_balance", _actor(asterbridge.e2002), employee="E1001", leave_type="EL")
    assert hr_bal["result"]["balances"][0]["available_days"] == 6.0


@needs_db
async def test_pending_onboarding_invalid_args_ambiguous_names_and_readonly(people):
    from app.security import hash_password
    from db.leave_repository import get_leave_balances
    from db.user_repository import create_user

    # Pending onboarding account
    pending = await create_user(
        name=f"Sam {people.tag}",
        email=f"sam1.{people.tag}@test.io",
        password_hash=hash_password("Pass123!"),
        role="employee",
        department="Engineering",
    )
    prof = await mcp_client.call_tool("get_employee_profile", _actor(pending))
    assert prof["result"]["employee"]["pending_onboarding"] is True
    assert "pending HR onboarding" in prof["result"]["notice"]

    bal = await mcp_client.call_tool("get_leave_balance", _actor(pending))
    assert bal["result"]["pending_onboarding"] is True
    assert bal["result"]["balances"] == []

    # Invalid arguments return clear errors
    bad_type = await mcp_client.call_tool("get_leave_balance", _actor(people.hr), leave_type="VACATION")
    assert "error" in bad_type["result"]
    bad_dates = await mcp_client.call_tool(
        "get_leave_requests", _actor(people.hr), start_from="2027-02-10", end_to="2027-02-01"
    )
    assert "error" in bad_dates["result"]

    # Ambiguous employee lookup by HR
    await create_user(
        name=f"Samir {people.tag}",
        email=f"sam2.{people.tag}@test.io",
        password_hash=hash_password("Pass123!"),
        role="employee",
        department="Engineering",
    )
    ambig = await mcp_client.call_tool("get_leave_balance", _actor(people.hr), employee="Sam")
    assert "candidates" in ambig["result"] and len(ambig["result"]["candidates"]) >= 2

    # Confirm read-only: balances remain untouched
    assert await get_leave_balances(pending.employee_id) == []


@needs_db
async def test_stem_fallback_and_existing_task_mcp(asterbridge):
    # Deterministic fallback routing enforces same RBAC tools
    r1 = await mcp_client._stem_route("How many earned leaves are available?", _actor(asterbridge.e1001))
    assert r1["tool_used"] == "get_leave_balance"
    assert r1["result"]["balances"][0]["available_days"] == 6.0

    r2 = await mcp_client._stem_route("Show the status of LV-27001", _actor(asterbridge.e1001))
    assert r2["tool_used"] == "get_leave_requests"
    assert r2["result"]["requests"][0]["request_id"] == "LV-27001"

    r3 = await mcp_client._stem_route("Who is my reporting manager?", _actor(asterbridge.e1001))
    assert r3["tool_used"] == "get_manager_details"
    assert r3["result"]["manager"]["name"] == "Neha Iyer"

    # Existing task MCP workflow still intact
    created = await mcp_client.call_tool("assign_task", _actor(asterbridge.e1001), title="Test task P4", assignees=["me"])
    tid = created["result"]["tasks"][0]["id"]
    queried = await mcp_client.call_tool("query_tasks", _actor(asterbridge.e1001), scope="mine")
    assert any(t["id"] == tid for t in queried["result"]["tasks"])
    updated = await mcp_client.call_tool("update_task", _actor(asterbridge.e1001), task_id=tid, status="done")
    assert updated["result"]["task"]["status"] == "done"
