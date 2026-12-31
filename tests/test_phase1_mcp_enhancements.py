"""Phase 1 tests: new MCP read/write tools, task confirmations, web_search removal, PDF viewer."""
import uuid
from datetime import date

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.main import app
from app.security import create_access_token, hash_password
from db import mcp_admin_service as admin_mcp
from db.department_repository import create_department
from db.models import Department, Notification, Task, User
from db.session import get_session
from db.user_repository import create_user
from db.vector_repository import delete_source
from mcp_server.client import mcp_client
from tests.conftest import needs_db


def _actor(u: User) -> dict:
    return {"id": u.id, "employee_id": u.employee_id, "name": u.name, "role": u.role}


async def test_mcp_catalog_has_24_tools_and_no_web_search():
    mcp_client._tool_catalog = None
    catalog = await mcp_client._load_tool_catalog()
    names = {t["name"] for t in catalog}
    assert "web_search" not in names
    assert len(names) == 45, f"Expected 45 MCP tools, got {len(names)}: {sorted(names)}"
    for required in (
        "get_department_stats",
        "get_upcoming_holidays",
        "get_audit_logs",
        "create_department",
        "assign_department_hr",
        "update_employee_profile",
        "mark_notifications_read",
        "assign_task",
        "update_task",
        "get_wfh_eligibility",
        "get_wfh_usage",
        "get_wfh_requests",
        "apply_wfh",
        "approve_wfh",
        "reject_wfh",
        "cancel_wfh",
    ):
        assert required in names, f"Missing MCP tool: {required}"


@needs_db
async def test_phase1_mcp_read_and_write_tools(schema):
    tag = uuid.uuid4().hex[:5].upper()
    pw = hash_password(f"Test#{tag}!")

    adm = await create_user(
        name=f"P1 Adm {tag}", email=f"p1a.{tag.lower()}@test.io", password_hash=pw,
        role="hr_admin", department="Executive", employee_id=f"P1A{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", office="Visakhapatnam", must_change_password=False,
    )
    hr1 = await create_user(
        name=f"P1 HR1 {tag}", email=f"p1h1.{tag.lower()}@test.io", password_hash=pw,
        role="dept_hr", department="HR", employee_id=f"P1H{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", office="Visakhapatnam", must_change_password=False,
    )
    hr2 = await create_user(
        name=f"P1 HR2 {tag}", email=f"p1h2.{tag.lower()}@test.io", password_hash=pw,
        role="dept_hr", department="HR", employee_id=f"P1J{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", office="Hyderabad", must_change_password=False,
    )
    d1 = await create_department(adm, code=f"D1{tag[:3]}", name=f"P1 Eng {tag}", hr_user_id=hr1.id)
    d2 = await create_department(adm, code=f"D2{tag[:3]}", name=f"P1 Fin {tag}", hr_user_id=hr2.id)
    mgr = await create_user(
        name=f"P1 Mgr {tag}", email=f"p1m.{tag.lower()}@test.io", password_hash=pw,
        role="manager", department=d1["name"], department_id=d1["id"], employee_id=f"P1M{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", office="Visakhapatnam", must_change_password=False,
    )
    emp = await create_user(
        name=f"P1 Emp {tag}", email=f"p1e.{tag.lower()}@test.io", password_hash=pw,
        role="employee", department=d1["name"], department_id=d1["id"], manager_id=mgr.employee_id,
        employee_id=f"P1E{tag}", joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", office="Visakhapatnam", job_title="Software Engineer",
        must_change_password=False,
    )

    # 1. get_department_stats RBAC
    st_adm = (await mcp_client.call_tool("get_department_stats", _actor(adm), department=f"{d1['name']}, {d2['name']}"))["result"]
    assert st_adm["count"] == 2
    st_hr1_ok = (await mcp_client.call_tool("get_department_stats", _actor(hr1), department=d1["code"]))["result"]
    assert st_hr1_ok["count"] == 1
    st_hr1_deny = (await mcp_client.call_tool("get_department_stats", _actor(hr1), department=d2["name"]))["result"]
    assert st_hr1_deny.get("error")
    st_emp_deny = (await mcp_client.call_tool("get_department_stats", _actor(emp)))["result"]
    assert st_emp_deny.get("unauthorized") is True

    # 2. get_upcoming_holidays (Visakhapatnam Jan 2027 vs Hyderabad vs unsupported year)
    hv = (await mcp_client.call_tool("get_upcoming_holidays", _actor(emp), year=2027, month=1))["result"]
    hdates = {h["date"] for h in hv["holidays"]}
    assert {"2027-01-01", "2027-01-15", "2027-01-26"} <= hdates
    hh = (await mcp_client.call_tool("get_upcoming_holidays", _actor(hr2), year=2027, month=1))["result"]
    assert "2027-01-14" in {h["date"] for h in hh["holidays"]}
    h_bad = (await mcp_client.call_tool("get_upcoming_holidays", _actor(emp), year=2028))["result"]
    assert h_bad["holidays"] == [] and h_bad["warning"]

    # 3. get_audit_logs RBAC + redaction
    al_adm = (await mcp_client.call_tool("get_audit_logs", _actor(adm), limit=10))["result"]
    assert al_adm["count"] >= 1
    al_emp = (await mcp_client.call_tool("get_audit_logs", _actor(emp)))["result"]
    assert al_emp.get("unauthorized") is True

    # 4. create_department confirmation-gated + RBAC + dup check + replay block
    assert (await admin_mcp.prepare_create_department(emp.id, thread_id=None, name="Bad", code="BAD1"))["unauthorized"] is True
    assert (await mcp_client.call_tool("create_department", _actor(adm), department_name=f"Data Science {tag}", code=f"DS{tag[:3]}"))["result"]["confirmation_required"] is True
    assert (await admin_mcp.prepare_create_department(adm.id, thread_id=None, name=d1["name"], code="NEW99"))["ok"] is False

    ds_name, ds_code = f"Data Science {tag}", f"DS{tag[:3]}"
    p_ds = await admin_mcp.prepare_create_department(adm.id, thread_id=None, name=ds_name, code=ds_code)
    assert p_ds["ok"] is True
    c_ds = (await mcp_client.call_tool("create_department", _actor(adm), department_name=ds_name, code=ds_code, confirmation_id=p_ds["confirmation_id"]))["result"]
    assert c_ds["created"] is True
    ds_id = c_ds["department"]["id"]
    # Replay blocked
    rep_ds = (await mcp_client.call_tool("create_department", _actor(adm), department_name=ds_name, code=ds_code, confirmation_id=p_ds["confirmation_id"]))["result"]
    assert rep_ds.get("duplicate_confirmation") is True

    # 5. assign_department_hr (reject employee, reject already-assigned dept, accept valid dept_hr)
    assert (await admin_mcp.prepare_assign_department_hr(adm.id, thread_id=None, department=ds_name, hr_user=emp.employee_id))["ok"] is False
    assert (await admin_mcp.prepare_assign_department_hr(adm.id, thread_id=None, department=d1["name"], hr_user=hr2.employee_id))["ok"] is False
    p_ahr = await admin_mcp.prepare_assign_department_hr(adm.id, thread_id=None, department=ds_name, hr_user=hr1.employee_id)
    assert p_ahr["ok"] is True
    c_ahr = (await mcp_client.call_tool(
        "assign_department_hr", _actor(adm),
        department_id=ds_id, hr_user_id=hr1.id,
        confirmation_payload=p_ahr["preview"], confirmation_id=p_ahr["confirmation_id"],
    ))["result"]
    assert c_ahr["assigned"] is True

    # 6. update_employee_profile (allow-list enforced, forbidden fields blocked)
    bad_f = (await mcp_client.call_tool(
        "update_employee_profile", _actor(adm),
        target_user_id=emp.id, updates={"role": "hr_admin"}, confirmation_payload={},
    ))["result"]
    assert bad_f.get("unauthorized") is True
    assert (await admin_mcp.prepare_update_employee_profile(emp.id, thread_id=None, employee=emp.employee_id, job_title="CEO"))["unauthorized"] is True
    p_up = await admin_mcp.prepare_update_employee_profile(hr1.id, thread_id=None, employee=emp.employee_id, job_title="Senior Software Engineer")
    assert p_up["ok"] is True
    c_up = (await mcp_client.call_tool(
        "update_employee_profile", _actor(hr1),
        target_user_id=emp.id, updates={"job_title": "Senior Software Engineer"},
        confirmation_payload=p_up["preview"], confirmation_id=p_up["confirmation_id"],
    ))["result"]
    assert c_up["updated"] is True and c_up["employee"]["job_title"] == "Senior Software Engineer"

    # 7. mark_notifications_read (ownership + confirmation)
    async with get_session() as s:
        n1 = Notification(user_id=emp.id, kind="info", title="P1 Notice", body="Hello", is_read=False)
        s.add(n1)
        await s.flush()
        n1_id = n1.id
    assert (await admin_mcp.prepare_mark_notifications_read(mgr.id, thread_id=None, notification_id=n1_id))["unauthorized"] is True
    p_nr = await admin_mcp.prepare_mark_notifications_read(emp.id, thread_id=None, notification_id=n1_id)
    assert p_nr["ok"] is True
    c_nr = (await mcp_client.call_tool(
        "mark_notifications_read", _actor(emp),
        notification_id=n1_id, mark_all=False, confirmation_id=p_nr["confirmation_id"],
    ))["result"]
    assert c_nr["marked_read"] is True and c_nr["affected_count"] == 1

    # 8. assign_task & update_task require confirmation
    unconf_t = (await mcp_client.call_tool("assign_task", _actor(mgr), title="Unconfirmed", assignees=[emp.employee_id]))["result"]
    assert unconf_t["confirmation_required"] is True
    p_at = await admin_mcp.prepare_assign_task(mgr.id, thread_id=None, title=f"API Test {tag}", assignees=[emp.employee_id], priority="high")
    assert p_at["ok"] is True
    c_at = (await mcp_client.call_tool(
        "assign_task", _actor(mgr), title=f"API Test {tag}", assignees=[emp.employee_id],
        priority="high", confirmation_id=p_at["confirmation_id"],
    ))["result"]
    assert c_at["count"] == 1
    tid = c_at["tasks"][0]["id"]
    p_ut = await admin_mcp.prepare_update_task(emp.id, thread_id=None, task_id=tid, status="done")
    c_ut = (await mcp_client.call_tool(
        "update_task", _actor(emp), task_id=tid, status="done", confirmation_id=p_ut["confirmation_id"],
    ))["result"]
    assert c_ut["task"]["status"] == "done"


@needs_db
async def test_original_document_viewer_and_path_traversal(schema):
    tag = uuid.uuid4().hex[:5]
    pw = hash_password(f"Doc#{tag}!")
    adm = await create_user(
        name=f"Doc Adm {tag}", email=f"da.{tag}@test.io", password_hash=pw,
        role="hr_admin", department="Executive", employee_id=f"DA{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", must_change_password=False,
    )
    emp = await create_user(
        name=f"Doc Emp {tag}", email=f"de.{tag}@test.io", password_hash=pw,
        role="employee", department="General", employee_id=f"DE{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", must_change_password=False,
    )
    adm_h = {"Authorization": f"Bearer {create_access_token(adm)}"}
    emp_h = {"Authorization": f"Bearer {create_access_token(emp)}"}
    tmp_name = f"viewer_test_{tag}.txt"

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Unauthenticated rejected
            assert (await client.get("/api/v1/documents/HR-01/file")).status_code == 401
            # Built-in policy PDF viewable by employee via policy ID and filename
            r_pid = await client.get("/api/v1/documents/HR-01/file", headers=emp_h)
            assert r_pid.status_code == 200 and r_pid.headers["content-type"] == "application/pdf"
            r_fn = await client.get("/api/v1/documents/HR-01_leave_policy.pdf/file", headers=emp_h)
            assert r_fn.status_code == 200 and r_fn.headers["content-type"] == "application/pdf"
            # Path traversal rejected
            for bad in ("..%2F..%2F.env", "..\\app\\config.py", "HR-99_missing.pdf"):
                r_bad = await client.get(f"/api/v1/documents/{bad}/file", headers=emp_h)
                assert r_bad.status_code in (400, 404), f"{bad} -> {r_bad.status_code}"
            # Upload persists original file and serves it back, then delete cleans up
            r_up = await client.post(
                "/api/v1/ingest", headers=adm_h,
                files={"files": (tmp_name, f"Policy viewer content {tag}".encode(), "text/plain")},
            )
            assert r_up.status_code == 200
            r_view = await client.get(f"/api/v1/documents/{tmp_name}/file", headers=emp_h)
            assert r_view.status_code == 200 and tag in r_view.text
            r_del = await client.delete(f"/api/v1/documents?source={tmp_name}", headers=adm_h)
            assert r_del.status_code == 200
            assert (await client.get(f"/api/v1/documents/{tmp_name}/file", headers=emp_h)).status_code == 404
    finally:
        await delete_source(tmp_name)
