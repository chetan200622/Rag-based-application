"""Phase 3 tests: HR models, onboarding, leave balances, RBAC, section-aware RAG & citations."""
from datetime import date
from pathlib import Path

import httpx
import pytest
from langchain_core.documents import Document as LCDocument
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from core.leave_policy import compute_initial_leave_entitlements
from graph.nodes import format_doc_citation
from graph.routing import verify_answer_function
from tests.conftest import needs_db

# ---------------------------------------------------------------------------
# Pure unit tests (no DB required)
# ---------------------------------------------------------------------------


def test_policy_entitlements_permanent_probation_snapshot():
    # Matches E1002 (joined 2026-11-16, permanent) as of 2027-01-08: 1 completed month -> 1.5 EL, 8 SL, 6 CL
    bal = compute_initial_leave_entitlements(
        employment_type="permanent",
        joining_date=date(2026, 11, 16),
        leave_year=2027,
        as_of=date(2027, 1, 8),
    )
    assert bal["EL"]["remaining_days"] == 1.5
    assert bal["SL"]["remaining_days"] == 8.0
    assert bal["CL"]["remaining_days"] == 6.0
    assert bal["EL"]["used_days"] == 0.0


def test_policy_entitlements_midyear_proration():
    # Permanent employee joining July 1, 2027 -> 6 remaining months -> 4.0 SL, 3.0 CL; 0.0 EL on day 1
    bal = compute_initial_leave_entitlements(
        employment_type="permanent",
        joining_date=date(2027, 7, 1),
        leave_year=2027,
        as_of=date(2027, 7, 1),
    )
    assert bal["EL"]["remaining_days"] == 0.0
    assert bal["SL"]["remaining_days"] == 4.0
    assert bal["CL"]["remaining_days"] == 3.0


def test_policy_entitlements_intern_and_fixed_term():
    # Matches E1006 (intern, joined 2026-12-01) as of 2027-01-08: 1 CL, 0 EL, 0 SL
    intern = compute_initial_leave_entitlements(
        employment_type="intern",
        joining_date=date(2026, 12, 1),
        leave_year=2027,
        as_of=date(2027, 1, 8),
    )
    assert intern["EL"]["remaining_days"] == 0.0
    assert intern["SL"]["remaining_days"] == 0.0
    assert intern["CL"]["remaining_days"] == 1.0

    fixed = compute_initial_leave_entitlements(
        employment_type="fixed_term",
        joining_date=date(2027, 1, 1),
        leave_year=2027,
        as_of=date(2027, 2, 1),
    )
    assert fixed["EL"]["remaining_days"] == 0.0
    assert fixed["SL"]["remaining_days"] == 0.0
    assert fixed["CL"]["remaining_days"] == 0.0


def test_format_doc_citation():
    doc = LCDocument(
        page_content="test",
        metadata={
            "document_id": "HR-01",
            "title": "Leave and Time-Off Policy",
            "section_id": "1.1",
            "section_title": "Annual leave entitlement",
            "page": 1,
        },
    )
    cit = format_doc_citation(doc)
    assert cit == "HR-01 — Leave and Time-Off Policy, Section 1.1 (Annual leave entitlement), Page 1"


def test_unavailable_verification_terminates_without_retry():
    assert verify_answer_function({"verification": "UNAVAILABLE", "retry_count": 0}) == "verified"


async def test_hardcoded_policy_mcp_tools_retired():
    from mcp_server.client import mcp_client

    mcp_client._tool_catalog = None
    catalog = await mcp_client._load_tool_catalog()
    names = {t["name"] for t in catalog}
    assert "fetch_company_policy" not in names
    assert "search_internal_knowledge" not in names
    assert {"assign_task", "query_tasks", "update_task", "get_employee_profile", "list_employees"} <= names


# ---------------------------------------------------------------------------
# Database, seeding, onboarding, constraints, RBAC, and ingestion tests
# ---------------------------------------------------------------------------


@needs_db
async def test_asterbridge_seed_idempotent_and_accurate(schema):
    from db.bootstrap import seed_asterbridge_data
    from db.leave_repository import get_leave_balances, get_leave_requests
    from db.models import LeaveBalance, LeaveRequest, User
    from db.session import get_session
    from db.user_repository import get_user_by_employee_id

    first = await seed_asterbridge_data("SeedPass123!")
    second = await seed_asterbridge_data("DifferentPassShouldNotOverwrite!")

    assert second == {"employees_created": 0, "balances_created": 0, "requests_created": 0}

    # Check 10 Asterbridge employees & manager relationships
    e1001 = await get_user_by_employee_id("E1001")
    e1002 = await get_user_by_employee_id("E1002")
    e1005 = await get_user_by_employee_id("E1005")
    e1006 = await get_user_by_employee_id("E1006")
    e2002 = await get_user_by_employee_id("E2002")
    e2003 = await get_user_by_employee_id("E2003")
    fin_alt = await get_user_by_employee_id("FIN-ALT01")

    assert e1001 and e1001.manager_id == "E2001" and e1001.office == "Visakhapatnam"
    assert e1001.probation_status == "completed" and e1001.employment_status == "confirmed"
    assert e1002 and e1002.probation_status == "on_probation" and e1002.employment_status == "probation"
    assert e1005 and e1005.manager_id == "E2003"
    assert e1006 and e1006.employment_type == "intern" and e1006.probation_status == "not_applicable"
    assert e2002 and e2002.role == "hr"
    assert e2003 and e2003.role == "manager"
    assert fin_alt and fin_alt.role == "manager"

    # Check password was NOT overwritten on second seed run
    from app.security import verify_password

    assert verify_password("SeedPass123!", e1001.password_hash)

    # Check 30 leave balances & E1001 / E1002 precision (no double reservation, no invented used_days)
    e1001_bals = {b["leave_type"]: b for b in await get_leave_balances("E1001", 2027)}
    assert e1001_bals["EL"]["remaining_days"] == 8.0
    assert e1001_bals["EL"]["reserved_days"] == 2.0
    assert e1001_bals["EL"]["available_days"] == 6.0
    assert e1001_bals["EL"]["allocated_days"] is None
    assert e1001_bals["EL"]["used_days"] is None

    e1002_bals = {b["leave_type"]: b for b in await get_leave_balances("E1002", 2027)}
    assert e1002_bals["EL"]["remaining_days"] == 1.5

    # Check ONLY 3 leave requests imported (WF-* and TR-* excluded)
    async with get_session() as session:
        reqs = (await session.execute(select(LeaveRequest.request_id))).scalars().all()
        bals_count = (
            await session.execute(
                select(func.count()).select_from(LeaveBalance).where(LeaveBalance.leave_year == 2027)
            )
        ).scalar_one()
    assert set(reqs) >= {"LV-27001", "LV-27002", "LV-27003"}
    assert "WF-27001" not in reqs and "WF-27002" not in reqs and "TR-27001" not in reqs
    assert bals_count >= 30

    lv3 = (await get_leave_requests("E1004"))[0]
    assert lv3["request_id"] == "LV-27003" and lv3["status"] == "rejected"
    assert lv3["manager_remarks"] == "Coverage unavailable"


@needs_db
async def test_onboarding_and_idempotent_balance_init(people):
    from app.security import hash_password
    from db.leave_repository import LeaveError, get_leave_balances, onboard_employee
    from db.user_repository import create_user

    new_emp = await create_user(
        name=f"NewHire {people.tag}",
        email=f"newhire.{people.tag}@test.io",
        password_hash=hash_password("Pass123!"),
        role="employee",
        department="Engineering",
    )
    assert new_emp.employment_status == "pending_onboarding"
    assert await get_leave_balances(new_emp.employee_id, 2027) == []

    # Non-HR cannot onboard
    with pytest.raises(LeaveError, match="Only HR"):
        await onboard_employee(
            people.mgr,
            new_emp.id,
            joining_date=date(2027, 7, 1),
            employment_type="permanent",
            employment_status="probation",
            manager_id=people.mgr.employee_id,
        )

    # HR onboards new hire -> prorated SL/CL, 0 used_days
    res = await onboard_employee(
        people.hr,
        new_emp.id,
        joining_date=date(2027, 7, 1),
        employment_type="permanent",
        employment_status="probation",
        manager_id=people.mgr.employee_id,
        office="Hyderabad",
        leave_year=2027,
        as_of=date(2027, 7, 1),
    )
    assert res["probation_status"] == "on_probation"
    assert res["manager_id"] == people.mgr.employee_id
    by_type = {b["leave_type"]: b for b in res["balances"]}
    assert by_type["SL"]["remaining_days"] == 4.0 and by_type["SL"]["used_days"] == 0.0
    assert by_type["CL"]["remaining_days"] == 3.0 and by_type["CL"]["used_days"] == 0.0
    assert by_type["EL"]["remaining_days"] == 0.0

    # Re-running onboarding must NOT reset or duplicate balances
    res2 = await onboard_employee(
        people.hr,
        new_emp.id,
        joining_date=date(2027, 7, 1),
        employment_type="permanent",
        employment_status="confirmed",
        manager_id=people.mgr.employee_id,
        leave_year=2027,
        as_of=date(2027, 10, 1),
    )
    assert len(res2["balances"]) == 3
    assert {b["leave_type"]: b["remaining_days"] for b in res2["balances"]}["SL"] == 4.0


@needs_db
async def test_leave_balance_and_request_constraints(people):
    from db.leave_repository import LeaveError, ensure_leave_balance
    from db.models import LeaveBalance, LeaveRequest
    from db.session import get_session

    # Repository & DB reject negative / over-reserved balances
    with pytest.raises(LeaveError):
        async with get_session() as session:
            await ensure_leave_balance(
                session, employee_id=people.eng1.employee_id, leave_type="EL", leave_year=2027,
                remaining_days=2.0, reserved_days=3.0,
            )

    with pytest.raises(IntegrityError):
        async with get_session() as session:
            session.add(
                LeaveBalance(
                    employee_id=people.eng1.employee_id, leave_type="EL", leave_year=2027,
                    remaining_days=-1.0, reserved_days=0.0,
                )
            )
            await session.flush()

    with pytest.raises(IntegrityError):
        async with get_session() as session:
            session.add(
                LeaveRequest(
                    request_id=f"LV-BAD-{people.tag}",
                    employee_id=people.eng1.employee_id,
                    manager_id=people.mgr.employee_id,
                    leave_type="EL",
                    start_date=date(2027, 2, 10),
                    end_date=date(2027, 2, 5),
                    working_days=1.0,
                    status="pending",
                    submitted_date=date(2027, 2, 1),
                )
            )
            await session.flush()


@needs_db
async def test_hr_only_api_rbac_and_directory_privacy(people):
    from app.main import app
    from app.security import create_access_token

    hr_hdr = {"Authorization": f"Bearer {create_access_token(people.hr)}"}
    mgr_hdr = {"Authorization": f"Bearer {create_access_token(people.mgr)}"}
    emp_hdr = {"Authorization": f"Bearer {create_access_token(people.eng1)}"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Manager & employee cannot upload or delete KB documents
        for hdr in (mgr_hdr, emp_hdr):
            r_up = await client.post(
                "/api/v1/ingest",
                headers=hdr,
                files=[("files", ("unauth.txt", b"hello", "text/plain"))],
            )
            assert r_up.status_code == 403
            r_del = await client.delete("/api/v1/documents", headers=hdr, params={"source": "HR-01_leave_policy.pdf"})
            assert r_del.status_code == 403

        # Employee directory hides email & private HR fields for colleagues, shows own
        r_dir = await client.get("/api/v1/users", headers=emp_hdr)
        assert r_dir.status_code == 200
        by_eid = {u["employee_id"]: u for u in r_dir.json()}
        assert "email" not in by_eid[people.eng2.employee_id]
        assert "joining_date" not in by_eid[people.eng2.employee_id]
        assert "probation_status" not in by_eid[people.eng2.employee_id]
        assert "email" in by_eid[people.eng1.employee_id]

        # Non-HR cannot call /users/{id}/onboard
        r_onb = await client.post(
            f"/api/v1/users/{people.eng1.id}/onboard",
            headers=mgr_hdr,
            json={"joining_date": "2027-01-01", "employment_type": "permanent", "employment_status": "probation"},
        )
        assert r_onb.status_code == 403


@needs_db
async def test_section_aware_pdf_ingestion_idempotency_and_retrieval(schema):
    from datetime import datetime, timezone

    from db.vector_repository import delete_source, search_documents
    from ingestion.pdf_ingestor import ingest_pdf

    repo_root = Path(__file__).resolve().parent.parent
    hr01 = repo_root / "intellihr_data" / "knowledge_base" / "HR-01_leave_policy.pdf"
    hr12 = repo_root / "intellihr_data" / "knowledge_base" / "HR-12_holiday_calendar_2027.pdf"

    for pdf, expected_chunks in ((hr01, 12), (hr12, 10)):
        started = datetime.now(timezone.utc)
        c1 = await ingest_pdf(str(pdf), source_name=pdf.name, uploaded_by="HR Test")
        await delete_source(pdf.name, before=started)
        assert c1 == expected_chunks

        # Repeat ingestion must replace without leaving duplicates
        started2 = datetime.now(timezone.utc)
        c2 = await ingest_pdf(str(pdf), source_name=pdf.name, uploaded_by="HR Test")
        replaced = await delete_source(pdf.name, before=started2)
        assert c2 == expected_chunks and replaced == expected_chunks

    hits1 = await search_documents("How many paid leave days does a permanent employee receive annually?", k=5)
    assert any(
        h.metadata.get("document_id") == "HR-01" and h.metadata.get("section_id") == "1.1"
        for h in hits1
    )
    assert hits1[0].metadata.get("page") in (1, 2)

    hits2 = await search_documents("Is January 15 2027 a company holiday in Visakhapatnam and Hyderabad?", k=5)
    assert any(
        h.metadata.get("document_id") == "HR-12" and h.metadata.get("section_id") == "12.4"
        for h in hits2
    )
