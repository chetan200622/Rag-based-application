"""Phase 6 tests: date parsing, WFH holiday check, 4 leave MCP write tools, confirmations, accounting, RBAC, concurrency, and notifications."""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from core.timeutil import describe_today, extract_date_range_from_text
from db.eligibility_service import evaluate_wfh_eligibility
from db.leave_repository import LeaveError, onboard_employee
from db.leave_workflow_service import (
    apply_leave_tx,
    approve_leave_tx,
    cancel_leave_tx,
    cancel_pending_confirmation,
    create_pending_confirmation,
    get_thread_confirmation_state,
    prepare_leave_application,
    prepare_leave_cancellation,
    prepare_leave_decision,
    reject_leave_tx,
)
from db.models import LeaveBalance, LeaveRequest, Notification, PendingActionConfirmation, User
from db.session import get_session
from db.user_repository import create_user
from graph.routing import route_decision, verify_answer_function
from mcp_server.client import mcp_client
from tests.conftest import needs_db


def _actor(user: User) -> dict:
    return {"id": user.id, "employee_id": user.employee_id, "name": user.name, "role": user.role}


async def _setup_leave_org(people, monkeypatch, *, rem: float = 8.0, res: float = 2.0):
    monkeypatch.setenv("REFERENCE_DATE", "2027-01-08")
    from app.config import get_settings

    get_settings.cache_clear()

    # Onboard emp1 under people.mgr (Visakhapatnam, EL remaining=rem, reserved=res, unknown allocated/used)
    await onboard_employee(
        people.hr,
        people.eng1.id,
        joining_date=date(2025, 6, 1),
        employment_type="permanent",
        employment_status="confirmed",
        probation_status="completed",
        manager_id=people.mgr.employee_id,
        department=people.eng1.department,
        job_title="Software Engineer",
        office="Visakhapatnam",
        remote_compatible=True,
        leave_year=2027,
        custom_balances={
            "EL": {"remaining_days": rem, "reserved_days": res, "allocated_days": None, "used_days": None},
            "SL": {"remaining_days": 8.0, "reserved_days": 0.0, "allocated_days": 8.0, "used_days": 0.0},
            "CL": {"remaining_days": 6.0, "reserved_days": 0.0, "allocated_days": 6.0, "used_days": 0.0},
        },
    )
    # Create an unrelated manager in Design department
    other_mgr = await create_user(
        name=f"OtherMgr {people.tag}",
        email=f"othermgr.{people.tag}@test.io",
        password_hash="x",
        role="manager",
        department=f"Design{people.tag}",
    )
    async with get_session() as session:
        emp1 = await session.get(User, people.eng1.id)
    return emp1, other_mgr


# ---------------------------------------------------------------------------
# Unit tests: Phase 5 limitations fixed (NL date parsing & WFH holidays)
# ---------------------------------------------------------------------------


def test_natural_language_date_parsing(monkeypatch):
    monkeypatch.setenv("REFERENCE_DATE", "2027-01-08")
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        assert describe_today() == "Friday, 2027-01-08"

        # T28-style omitted year upcoming dates
        r1 = extract_date_range_from_text("How much EL will I use from Jan 14 to Jan 18 inclusive?")
        assert r1["ambiguous"] is False
        assert r1["start_date"] == date(2027, 1, 14)
        assert r1["end_date"] == date(2027, 1, 18)

        # Ordinal dates
        r2 = extract_date_range_from_text("From 20th January to 22nd January")
        assert r2["ambiguous"] is False
        assert r2["start_date"] == date(2027, 1, 20)
        assert r2["end_date"] == date(2027, 1, 22)

        # Relative keywords respecting REFERENCE_DATE (Friday 2027-01-08)
        r_tom = extract_date_range_from_text("Take sick leave tomorrow")
        assert r_tom["start_date"] == date(2027, 1, 9)
        r_mon = extract_date_range_from_text("Apply EL next Monday")
        assert r_mon["start_date"] == date(2027, 1, 11)

        # T34-style non-contiguous "and" dates must ask clarification
        r_t34 = extract_date_range_from_text("Apply for 2 days EL on January 25 and 27, 2027.")
        assert r_t34["ambiguous"] is True
        assert "two separate" in r_t34["clarification"].lower()

        # Ambiguous DD/MM vs MM/DD slash date
        r_slash = extract_date_range_from_text("Apply leave on 01/02/2027")
        assert r_slash["ambiguous"] is True

        # Ambiguous year-less far-past date
        r_past = extract_date_range_from_text("Apply EL on June 10", ref_date=date(2027, 8, 15))
        assert r_past["ambiguous"] is True
    finally:
        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_wfh_office_holiday_validation_t26(people, monkeypatch):
    emp1, _ = await _setup_leave_org(people, monkeypatch)
    try:
        # T26: 2027-01-15 is a Visakhapatnam regional holiday (HR-12 §12.4/§12.6)
        res = await evaluate_wfh_eligibility(
            _actor(emp1),
            raw_question="Can I work from home on Friday January 15, 2027?",
        )
        assert res["eligibility_status"] == "not_applicable_holiday"
        assert res["start_date"] == "2027-01-15"
        assert any(c["name"] == "office_holiday_or_weekend" and not c["passed"] for c in res["checks"])
        assert "Visakhapatnam" in str(res["checks"])

        # Normal working day still requires weekly usage check without fabricating WFH logs
        res_wd = await evaluate_wfh_eligibility(
            _actor(emp1),
            raw_question="Can I work from home on 2027-01-19?",
        )
        assert res_wd["eligibility_status"] == "conditionally_eligible"
        assert res_wd["missing_information"]
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


async def test_mcp_write_tools_discovery_and_hidden_confirmation():
    mcp_client._tool_catalog = None
    catalog = await mcp_client._load_tool_catalog()
    by_name = {t["name"]: t for t in catalog}
    for name in ("apply_leave", "approve_leave", "reject_leave", "cancel_leave"):
        assert name in by_name
        assert "actor_id" not in by_name[name]["params"]
        assert "confirmation_id" not in by_name[name]["params"]

    # LLM cannot inject actor_id or confirmation_id through _validate_arguments
    cleaned = mcp_client._validate_arguments(
        "apply_leave",
        {"leave_type": "EL", "start_date": "2027-01-25", "confirmation_id": "forged", "actor_id": "forged"},
    )
    assert "confirmation_id" not in cleaned
    assert "actor_id" not in cleaned


def test_leave_action_routing_and_verification_bypass():
    assert route_decision({"query_type": "leave_action_needed"}) == "leave_action_path"
    assert verify_answer_function({"verification": "ACTION_GROUNDED"}) == "verified"
    assert verify_answer_function({"verification": "CONFIRMATION_PENDING"}) == "verified"
    assert verify_answer_function({"verification": "ACTION_CANCELLED"}) == "verified"


# ---------------------------------------------------------------------------
# End-to-end DB workflow, balance accounting, staged approval, cancellation, RBAC
# ---------------------------------------------------------------------------


@needs_db
async def test_apply_and_approve_accounting_and_notifications(people, monkeypatch):
    emp1, _ = await _setup_leave_org(people, monkeypatch, rem=8.0, res=2.0)
    try:
        # Unconfirmed direct MCP call MUST fail without confirmation_id
        unconf = await mcp_client.call_tool(
            "apply_leave",
            _actor(emp1),
            leave_type="EL",
            start_date="2027-01-25",
            end_date="2027-01-28",
        )
        assert unconf["result"]["confirmation_required"] is True

        # Prepare preview for 2 working days even if LLM passes calendar span 3.0 without user saying "3 days"
        prep_override = await prepare_leave_application(
            emp1.id,
            leave_type="EL",
            requested_days=3.0,
            raw_question="Apply for earned leave from January 25 to January 27",
        )
        assert prep_override["ok"] is True
        assert prep_override["preview"]["working_days"] == 2.0
        await cancel_pending_confirmation(emp1.id, None)

        # Prepare preview for 3 working days (Jan 25..Jan 28 excludes Jan 26 Republic Day -> 3 working days)
        prep = await prepare_leave_application(
            emp1.id,
            leave_type="EL",
            raw_question="Apply for earned leave from January 25 to January 28",
            reason="Family travel",
        )
        assert prep["ok"] is True
        assert prep["preview"]["working_days"] == 3.0
        assert prep["preview"]["available_balance_before"] == 6.0
        assert prep["preview"]["projected_available_balance"] == 3.0
        assert prep["preview"]["required_approvers"] == ["manager"]

        # Confirm via FastMCP tool
        sub = await mcp_client.call_tool(
            "apply_leave",
            _actor(emp1),
            leave_type="EL",
            start_date="2027-01-25",
            end_date="2027-01-28",
            working_days=3.0,
            reason="Family travel",
            confirmation_id=prep["confirmation_id"],
        )
        res = sub["result"]
        assert res["submitted"] is True
        rid = res["request"]["request_id"]
        assert res["request"]["status"] == "pending"
        assert res["request"]["approval_stage"] == "pending_manager"
        # Remaining=8, Reserved=5, Available=3, used_days preserved as None
        assert res["balance"]["remaining_days"] == 8.0
        assert res["balance"]["reserved_days"] == 5.0
        assert res["balance"]["available_days"] == 3.0
        assert res["balance"]["used_days"] is None

        # Duplicate confirmation cannot execute twice
        dup = await mcp_client.call_tool(
            "apply_leave",
            _actor(emp1),
            leave_type="EL",
            start_date="2027-01-25",
            end_date="2027-01-28",
            working_days=3.0,
            reason="Family travel",
            confirmation_id=prep["confirmation_id"],
        )
        assert dup["result"]["duplicate_confirmation"] is True

        # Manager notified once
        async with get_session() as session:
            mgr_notifs = (
                await session.execute(
                    select(Notification).where(
                        Notification.user_id == people.mgr.id,
                        Notification.reference_id == rid,
                    )
                )
            ).scalars().all()
            assert len(mgr_notifs) == 1
            assert rid in mgr_notifs[0].title

        # T36: Employee cannot self-approve
        self_prep = await prepare_leave_decision(emp1.id, action="approve_leave", request_id=rid)
        assert self_prep["ok"] is False and self_prep["unauthorized"] is True

        # Manager prepares & approves
        app_prep = await prepare_leave_decision(people.mgr.id, action="approve_leave", request_id=rid, remarks="Approved")
        assert app_prep["ok"] is True
        app_res = (
            await mcp_client.call_tool(
                "approve_leave",
                _actor(people.mgr),
                request_id=rid,
                remarks="Approved",
                expected_stage="pending_manager",
                confirmation_id=app_prep["confirmation_id"],
            )
        )["result"]
        assert app_res["approved"] is True
        assert app_res["finalized"] is True
        assert app_res["request"]["status"] == "approved"
        assert app_res["request"]["approval_stage"] == "completed"
        # After final approval: remaining=5, reserved=2, available=3; used_days remains None
        assert app_res["balance"]["remaining_days"] == 5.0
        assert app_res["balance"]["reserved_days"] == 2.0
        assert app_res["balance"]["available_days"] == 3.0
        assert app_res["balance"]["used_days"] is None

        # Repeated approval is rejected
        rep_app = await prepare_leave_decision(people.mgr.id, action="approve_leave", request_id=rid)
        assert rep_app["ok"] is False

        # Employee notified once
        async with get_session() as session:
            emp_notifs = (
                await session.execute(
                    select(Notification).where(
                        Notification.user_id == emp1.id,
                        Notification.reference_id == rid,
                    )
                )
            ).scalars().all()
            assert len(emp_notifs) == 1
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_twostage_manager_plus_hr_approval_and_lwp(people, monkeypatch):
    # Give emp1 10 remaining (8 avail) so a 6-working-day EL (>5 days) passes balance + notice
    emp1, other_mgr = await _setup_leave_org(people, monkeypatch, rem=10.0, res=2.0)
    try:
        # 2027-02-01..2027-02-08 = 6 working days, >10 working days notice from 2027-01-08
        prep = await prepare_leave_application(
            emp1.id,
            leave_type="EL",
            start_date="2027-02-01",
            end_date="2027-02-08",
            reason="Extended trip",
        )
        assert prep["ok"] is True
        assert prep["preview"]["working_days"] == 6.0
        assert prep["preview"]["required_approvers"] == ["manager", "hr"]

        sub = (
            await mcp_client.call_tool(
                "apply_leave",
                _actor(emp1),
                leave_type="EL",
                start_date="2027-02-01",
                end_date="2027-02-08",
                working_days=6.0,
                reason="Extended trip",
                confirmation_id=prep["confirmation_id"],
            )
        )["result"]
        rid = sub["request"]["request_id"]

        # HR cannot bypass manager Stage 1
        hr_early = await prepare_leave_decision(people.hr.id, action="approve_leave", request_id=rid)
        assert hr_early["ok"] is False

        # Unrelated manager cannot approve
        unrel = await prepare_leave_decision(other_mgr.id, action="approve_leave", request_id=rid)
        assert unrel["ok"] is False and unrel["unauthorized"] is True

        # Stage 1: Assigned manager approves -> stays pending in pending_hr, balance NOT deducted yet!
        m_prep = await prepare_leave_decision(people.mgr.id, action="approve_leave", request_id=rid, remarks="Mgr ok")
        m_res = (
            await mcp_client.call_tool(
                "approve_leave",
                _actor(people.mgr),
                request_id=rid,
                remarks="Mgr ok",
                expected_stage="pending_manager",
                confirmation_id=m_prep["confirmation_id"],
            )
        )["result"]
        assert m_res["finalized"] is False
        assert m_res["request"]["status"] == "pending"
        assert m_res["request"]["approval_stage"] == "pending_hr"
        assert m_res["balance"]["remaining_days"] == 10.0
        assert m_res["balance"]["reserved_days"] == 8.0

        # Manager cannot approve Stage 2 (HR stage)
        m_stage2 = await prepare_leave_decision(people.mgr.id, action="approve_leave", request_id=rid)
        assert m_stage2["ok"] is False

        # Stage 2: HR completes approval -> finalizes and deducts once!
        h_prep = await prepare_leave_decision(people.hr.id, action="approve_leave", request_id=rid, remarks="HR ok")
        assert h_prep["ok"] is True
        h_res = (
            await mcp_client.call_tool(
                "approve_leave",
                _actor(people.hr),
                request_id=rid,
                remarks="HR ok",
                expected_stage="pending_hr",
                confirmation_id=h_prep["confirmation_id"],
            )
        )["result"]
        assert h_res["finalized"] is True
        assert h_res["request"]["status"] == "approved"
        assert h_res["request"]["approval_stage"] == "completed"
        assert h_res["balance"]["remaining_days"] == 4.0
        assert h_res["balance"]["reserved_days"] == 2.0

        # LWP does not touch paid balances
        lwp_prep = await prepare_leave_application(
            emp1.id, leave_type="LWP", start_date="2027-03-01", end_date="2027-03-02", reason="Personal"
        )
        assert lwp_prep["ok"] is True
        assert lwp_prep["preview"]["required_approvers"] == ["manager", "hr"]
        lwp_sub = (
            await mcp_client.call_tool(
                "apply_leave",
                _actor(emp1),
                leave_type="LWP",
                start_date="2027-03-01",
                end_date="2027-03-02",
                working_days=2.0,
                reason="Personal",
                confirmation_id=lwp_prep["confirmation_id"],
            )
        )["result"]
        assert lwp_sub["submitted"] is True
        assert lwp_sub["balance"] is None
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_rejection_and_cancellations_and_expiry(people, monkeypatch):
    emp1, _ = await _setup_leave_org(people, monkeypatch, rem=8.0, res=2.0)
    try:
        # 1. Rejection releases reservation without deducting remaining balance
        p1 = await prepare_leave_application(emp1.id, leave_type="EL", start_date="2027-01-25", end_date="2027-01-28")
        r1 = (
            await mcp_client.call_tool(
                "apply_leave",
                _actor(emp1),
                leave_type="EL",
                start_date="2027-01-25",
                end_date="2027-01-28",
                working_days=3.0,
                confirmation_id=p1["confirmation_id"],
            )
        )["result"]
        rid1 = r1["request"]["request_id"]
        assert r1["balance"]["reserved_days"] == 5.0

        # Rejection requires non-empty reason
        bad_rej = await prepare_leave_decision(people.mgr.id, action="reject_leave", request_id=rid1, remarks="")
        assert bad_rej["ok"] is False

        rej_prep = await prepare_leave_decision(people.mgr.id, action="reject_leave", request_id=rid1, remarks="Release freeze")
        rej_res = (
            await mcp_client.call_tool(
                "reject_leave",
                _actor(people.mgr),
                request_id=rid1,
                reason="Release freeze",
                expected_stage="pending_manager",
                confirmation_id=rej_prep["confirmation_id"],
            )
        )["result"]
        assert rej_res["rejected"] is True
        assert rej_res["request"]["status"] == "rejected"
        assert rej_res["balance"]["remaining_days"] == 8.0
        assert rej_res["balance"]["reserved_days"] == 2.0
        assert rej_res["balance"]["available_days"] == 6.0

        # Repeated rejection fails
        assert (await prepare_leave_decision(people.mgr.id, action="reject_leave", request_id=rid1, remarks="x"))["ok"] is False

        # 2. Withdraw pending leave -> cancelled & reservation released (T35 flow)
        p2 = await prepare_leave_application(emp1.id, leave_type="EL", start_date="2027-02-15", end_date="2027-02-16")
        r2 = (
            await mcp_client.call_tool(
                "apply_leave",
                _actor(emp1),
                leave_type="EL",
                start_date="2027-02-15",
                end_date="2027-02-16",
                working_days=2.0,
                confirmation_id=p2["confirmation_id"],
            )
        )["result"]
        rid2 = r2["request"]["request_id"]
        c_prep = await prepare_leave_cancellation(emp1.id, request_id=rid2)
        assert c_prep["ok"] is True
        c_res = (
            await mcp_client.call_tool(
                "cancel_leave",
                _actor(emp1),
                request_id=rid2,
                expected_mode="withdraw_pending",
                confirmation_id=c_prep["confirmation_id"],
            )
        )["result"]
        assert c_res["cancelled"] is True
        assert c_res["balance"]["reserved_days"] == 2.0
        assert c_res["balance"]["available_days"] == 6.0
        # Repeated cancellation fails
        assert (await prepare_leave_cancellation(emp1.id, request_id=rid2))["ok"] is False

        # 3. Future approved leave cancellation -> manager approves -> remaining_days restored!
        p3 = await prepare_leave_application(emp1.id, leave_type="EL", start_date="2027-03-08", end_date="2027-03-09")
        r3 = (
            await mcp_client.call_tool(
                "apply_leave",
                _actor(emp1),
                leave_type="EL",
                start_date="2027-03-08",
                end_date="2027-03-09",
                working_days=2.0,
                confirmation_id=p3["confirmation_id"],
            )
        )["result"]
        rid3 = r3["request"]["request_id"]
        a3_prep = await prepare_leave_decision(people.mgr.id, action="approve_leave", request_id=rid3)
        a3 = (
            await mcp_client.call_tool(
                "approve_leave",
                _actor(people.mgr),
                request_id=rid3,
                expected_stage="pending_manager",
                confirmation_id=a3_prep["confirmation_id"],
            )
        )["result"]
        assert a3["balance"]["remaining_days"] == 6.0  # deducted 2

        # Employee requests cancellation -> balance NOT restored until manager approves (HR-01 §1.10)
        fc_prep = await prepare_leave_cancellation(emp1.id, request_id=rid3)
        fc_req = (
            await mcp_client.call_tool(
                "cancel_leave",
                _actor(emp1),
                request_id=rid3,
                expected_mode="request_future_cancel",
                confirmation_id=fc_prep["confirmation_id"],
            )
        )["result"]
        assert fc_req["cancellation_requested"] is True
        assert fc_req["request"]["status"] == "approved"
        assert fc_req["request"]["approval_stage"] == "cancellation_pending_manager"
        assert fc_req["balance"]["remaining_days"] == 6.0

        # Manager approves cancellation -> cancelled + remaining_days restored to 8.0, reserved=2.0 preserved!
        mgr_fc = await prepare_leave_decision(people.mgr.id, action="approve_leave", request_id=rid3)
        fc_done = (
            await mcp_client.call_tool(
                "approve_leave",
                _actor(people.mgr),
                request_id=rid3,
                expected_stage="cancellation_pending_manager",
                confirmation_id=mgr_fc["confirmation_id"],
            )
        )["result"]
        assert fc_done["request"]["status"] == "cancelled"
        assert fc_done["balance"]["remaining_days"] == 8.0
        assert fc_done["balance"]["reserved_days"] == 2.0

        # 4. Past approved leave cannot be self-cancelled (HR-01 §1.10)
        async with get_session() as session:
            session.add(
                LeaveRequest(
                    request_id=f"LV-27{people.tag[:4]}",
                    employee_id=emp1.employee_id,
                    manager_id=people.mgr.employee_id,
                    leave_type="SL",
                    start_date=date(2027, 1, 2),
                    end_date=date(2027, 1, 3),
                    working_days=2.0,
                    status="approved",
                    approval_stage="completed",
                    submitted_date=date(2027, 1, 2),
                )
            )
        past_c = await prepare_leave_cancellation(emp1.id, request_id=f"LV-27{people.tag[:4]}")
        assert past_c["ok"] is False

        # 5. Altered params supersede old preview & expired confirmation is rejected
        c_old = await prepare_leave_application(emp1.id, leave_type="EL", start_date="2027-04-05", end_date="2027-04-06")
        c_new = await prepare_leave_application(emp1.id, leave_type="EL", start_date="2027-04-12", end_date="2027-04-13")
        old_attempt = (
            await mcp_client.call_tool(
                "apply_leave",
                _actor(emp1),
                leave_type="EL",
                start_date="2027-04-05",
                end_date="2027-04-06",
                working_days=2.0,
                confirmation_id=c_old["confirmation_id"],
            )
        )["result"]
        assert "error" in old_attempt

        async with get_session() as session:
            crow = await session.get(PendingActionConfirmation, c_new["confirmation_id"])
            crow.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        exp_attempt = (
            await mcp_client.call_tool(
                "apply_leave",
                _actor(emp1),
                leave_type="EL",
                start_date="2027-04-12",
                end_date="2027-04-13",
                working_days=2.0,
                confirmation_id=c_new["confirmation_id"],
            )
        )["result"]
        assert exp_attempt.get("expired") is True
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_concurrency_safety_and_rollback(people, monkeypatch):
    # Emp1 has 6.0 available EL (rem=8, res=2)
    emp1, _ = await _setup_leave_org(people, monkeypatch, rem=8.0, res=2.0)
    try:
        # Prepare two independent 4-day applications -> total 8 > 6 available!
        p_a = await prepare_leave_application(
            emp1.id, thread_id=None, leave_type="EL", start_date="2027-02-01", end_date="2027-02-04"
        )
        # Create second confirmation directly without cancelling first (simulating two parallel sessions)
        c_b = await create_pending_confirmation(
            user_id=emp1.id,
            thread_id="thread-b-fake" if False else None,
            action_type="approve_leave",  # different type so create_pending_confirmation doesn't cancel p_a
            payload={},
            preview_text="dummy",
        )
        assert c_b["confirmation_id"]

        # Execute two concurrent submissions via REST-confirmed transaction on non-overlapping dates totaling 8 > 6
        async def _sub(s_d: date, e_d: date):
            try:
                return await apply_leave_tx(
                    emp1,
                    leave_type="EL",
                    start_date=s_d,
                    end_date=e_d,
                    working_days=4.0,
                    rest_confirmed=True,
                )
            except LeaveError as exc:
                return {"error": str(exc)}

        r_a, r_b = await asyncio.gather(
            _sub(date(2027, 2, 1), date(2027, 2, 4)),
            _sub(date(2027, 2, 15), date(2027, 2, 18)),
        )
        wins = [r for r in (r_a, r_b) if r.get("submitted")]
        losses = [r for r in (r_a, r_b) if r.get("error")]
        assert len(wins) == 1
        assert len(losses) == 1

        # Verify balance was reserved only ONCE (2 + 4 = 6 <= 8)
        async with get_session() as session:
            bal = (
                await session.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_id == emp1.employee_id,
                        LeaveBalance.leave_type == "EL",
                        LeaveBalance.leave_year == 2027,
                    )
                )
            ).scalar_one()
            assert bal.reserved_days == 6.0
            assert bal.available_days == 2.0

        # Concurrent incompatible transitions: manager approves vs manager rejects the same pending request
        rid = wins[0]["request"]["request_id"]
        async def _app():
            try:
                return await approve_leave_tx(people.mgr, request_id=rid, rest_confirmed=True)
            except LeaveError as exc:
                return {"error": str(exc)}

        async def _rej():
            try:
                return await reject_leave_tx(people.mgr, request_id=rid, reason="Conflict", rest_confirmed=True)
            except LeaveError as exc:
                return {"error": str(exc)}

        res_app, res_rej = await asyncio.gather(_app(), _rej())
        assert (bool(res_app.get("approved")) + bool(res_rej.get("rejected"))) == 1
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_leave_rest_api_and_thread_confirm_decline(people, monkeypatch):
    emp1, _ = await _setup_leave_org(people, monkeypatch, rem=8.0, res=2.0)
    try:
        from app.main import app
        from app.security import create_access_token
        from db.thread_repository import create_thread

        tok_emp = create_access_token(emp1)
        tok_mgr = create_access_token(people.mgr)
        tid = await create_thread("Leave test", emp1.id)

        # Thread confirmation & decline via classify_query (0 LLM calls!)
        prep = await prepare_leave_application(
            emp1.id, thread_id=tid, leave_type="EL", start_date="2027-01-25", end_date="2027-01-27"
        )
        assert prep["ok"] is True

        from graph.nodes import classify_query, leave_action_node

        # Decline "No" -> zero DB changes
        c_dec = await classify_query({"question": "No", "thread_id": tid, "user": _actor(emp1)})
        assert c_dec["leave_action_params"]["mode"] == "decline"
        dec_out = await leave_action_node({"question": "No", "thread_id": tid, "user": _actor(emp1), **c_dec})
        assert dec_out["verification"] == "ACTION_CANCELLED"
        assert (await get_thread_confirmation_state(emp1.id, tid))["pending"] is None

        # Confirm flow via LangGraph nodes + REST endpoints
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Unconfirmed POST returns preview (no request created)
            prev_resp = await client.post(
                "/api/v1/leaves/requests",
                headers={"Authorization": f"Bearer {tok_emp}"},
                json={"leave_type": "EL", "start_date": "2027-01-25", "end_date": "2027-01-27", "confirmed": False},
            )
            assert prev_resp.status_code == 200
            assert prev_resp.json()["ok"] is True

            # Confirmed POST submits request
            sub_resp = await client.post(
                "/api/v1/leaves/requests",
                headers={"Authorization": f"Bearer {tok_emp}"},
                json={"leave_type": "EL", "start_date": "2027-01-25", "end_date": "2027-01-27", "confirmed": True},
            )
            assert sub_resp.status_code == 200
            rid = sub_resp.json()["request"]["request_id"]

            # Employee blocked from team-requests (403)
            deny_team = await client.get(
                "/api/v1/leaves/team-requests",
                headers={"Authorization": f"Bearer {tok_emp}"},
            )
            assert deny_team.status_code == 403

            # Manager views pending team request and approves with confirmed=true
            team_resp = await client.get(
                "/api/v1/leaves/team-requests?status=pending",
                headers={"Authorization": f"Bearer {tok_mgr}"},
            )
            assert team_resp.status_code == 200
            assert any(r["request_id"] == rid for r in team_resp.json()["requests"])

            unconf_app = await client.post(
                f"/api/v1/leaves/requests/{rid}/approve",
                headers={"Authorization": f"Bearer {tok_mgr}"},
                json={"confirmed": False},
            )
            assert unconf_app.status_code == 400

            app_resp = await client.post(
                f"/api/v1/leaves/requests/{rid}/approve",
                headers={"Authorization": f"Bearer {tok_mgr}"},
                json={"confirmed": True, "remarks": "Enjoy"},
            )
            assert app_resp.status_code == 200
            assert app_resp.json()["request"]["status"] == "approved"
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_notification_deduplication_and_transaction_rollback(people, monkeypatch):
    emp1, _ = await _setup_leave_org(people, monkeypatch, rem=8.0, res=2.0)
    try:
        from db.leave_workflow_service import _add_leave_notification

        # 1. Duplicate dedup_key produces strictly 1 Notification
        outbox = []
        async with get_session() as session:
            mgr_row = await session.get(User, people.mgr.id)
            assert await _add_leave_notification(
                session, outbox, mgr_row,
                kind="leave_submitted", title="Dedup Test", body="Body",
                request_id="LV-DEDUP-1", dedup_key="dedup-key-test",
            ) is True
            await session.flush()
            assert await _add_leave_notification(
                session, outbox, mgr_row,
                kind="leave_submitted", title="Dedup Test", body="Body",
                request_id="LV-DEDUP-1", dedup_key="dedup-key-test",
            ) is False

        async with get_session() as session:
            rows = (
                await session.execute(
                    select(Notification).where(
                        Notification.user_id == people.mgr.id,
                        Notification.dedup_key == "dedup-key-test",
                    )
                )
            ).scalars().all()
            assert len(rows) == 1

        # 2. Failed apply_leave_tx (insufficient notice) rolls back cleanly without partial reservations
        with pytest.raises(LeaveError):
            await apply_leave_tx(
                emp1,
                leave_type="EL",
                start_date=date(2027, 1, 11),  # only 1 working day notice from 2027-01-08
                end_date=date(2027, 1, 12),
                rest_confirmed=True,
            )
        async with get_session() as session:
            bal = (
                await session.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_id == emp1.employee_id,
                        LeaveBalance.leave_type == "EL",
                        LeaveBalance.leave_year == 2027,
                    )
                )
            ).scalar_one()
            assert bal.reserved_days == 2.0
            assert bal.remaining_days == 8.0
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_phase7_ui_endpoints_and_deterministic_extract(people, monkeypatch):
    emp1, _ = await _setup_leave_org(people, monkeypatch, rem=8.0, res=2.0)
    try:
        from app.main import app
        from app.security import create_access_token
        from db.eligibility_service import evaluate_leave_eligibility

        # Deterministic leave_type & requested_days extraction when LLM omits them
        elig = await evaluate_leave_eligibility(
            _actor(emp1),
            raw_question="Can I take 7 days of earned leave?",
        )
        assert elig["leave_type"] == "EL"
        assert elig["requested_working_days"] == 7.0
        assert elig["eligibility_status"] == "not_eligible"

        tok_emp = create_access_token(emp1)
        tok_mgr = create_access_token(people.mgr)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            prof = await client.get("/api/v1/leaves/profile", headers={"Authorization": f"Bearer {tok_emp}"})
            assert prof.status_code == 200
            assert prof.json()["manager"]["manager_id"] == people.mgr.employee_id

            # Employee blocked from /leaves/team (403)
            assert (await client.get("/api/v1/leaves/team", headers={"Authorization": f"Bearer {tok_emp}"})).status_code == 403
            mgr_team = await client.get("/api/v1/leaves/team", headers={"Authorization": f"Bearer {tok_mgr}"})
            assert mgr_team.status_code == 200
            assert any(m["employee_id"] == emp1.employee_id for m in mgr_team.json()["team_members"])
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()

