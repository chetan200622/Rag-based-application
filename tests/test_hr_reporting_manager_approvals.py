"""Regression tests for Option 2 + Approach B1: HR acting as reporting manager & independent two-stage approval."""
from datetime import date

from sqlalchemy import select

from app.security import create_access_token
from db.eligibility_service import evaluate_wfh_eligibility
from db.leave_repository import onboard_employee
from db.leave_workflow_service import (
    SINGLE_HR_WARNING,
    approve_leave_tx,
    prepare_leave_cancellation,
    prepare_leave_decision,
)
from db.models import LeaveBalance, LeaveRequest, Notification, User
from db.session import get_session
from db.user_repository import create_user
from mcp_server.client import mcp_client
from tests.conftest import needs_db


def _actor(user: User) -> dict:
    return {"id": user.id, "employee_id": user.employee_id, "name": user.name, "role": user.role}


async def _onboard_under(people, emp_user: User, manager_eid: str, *, el_rem: float = 15.0, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setenv("REFERENCE_DATE", "2027-01-08")
        from app.config import get_settings

        get_settings.cache_clear()
    await onboard_employee(
        people.hr,
        emp_user.id,
        joining_date=date(2025, 6, 1),
        employment_type="permanent",
        employment_status="confirmed",
        probation_status="completed",
        manager_id=manager_eid,
        department=emp_user.department,
        job_title="Software Engineer",
        office="Visakhapatnam",
        remote_compatible=True,
        leave_year=2027,
        custom_balances={
            "EL": {"remaining_days": el_rem, "reserved_days": 0.0, "allocated_days": el_rem, "used_days": 0.0},
            "SL": {"remaining_days": 8.0, "reserved_days": 0.0, "allocated_days": 8.0, "used_days": 0.0},
            "CL": {"remaining_days": 6.0, "reserved_days": 0.0, "allocated_days": 6.0, "used_days": 0.0},
        },
    )
    async with get_session() as session:
        return await session.get(User, emp_user.id)


@needs_db
async def test_hr_as_reporting_manager_single_stage_rest_and_mcp(people, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from app.main import app

    try:
        emp = await _onboard_under(people, people.eng1, people.hr.employee_id, el_rem=12.0, monkeypatch=monkeypatch)
        hr2 = await create_user(
            name=f"HR2 {people.tag}",
            email=f"hr2.opt2.{people.tag}@test.io",
            password_hash="x",
            role="hr",
            department="HR",
        )
        other_mgr = await create_user(
            name=f"OtherMgr {people.tag}",
            email=f"omgr.opt2.{people.tag}@test.io",
            password_hash="x",
            role="manager",
            department=f"Other{people.tag}",
        )

        tok_emp = create_access_token(emp)
        tok_hr1 = create_access_token(people.hr)
        tok_hr2 = create_access_token(hr2)
        tok_omgr = create_access_token(other_mgr)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Employee submits 2-day EL (single-stage) while HR1 is reporting manager
            sub = await client.post(
                "/api/v1/leaves/requests",
                headers={"Authorization": f"Bearer {tok_emp}"},
                json={"leave_type": "EL", "start_date": "2027-01-27", "end_date": "2027-01-28", "confirmed": True},
            )
            assert sub.status_code == 200
            rid1 = sub.json()["request"]["request_id"]
            assert sub.json()["request"]["manager_id"] == people.hr.employee_id
            assert sub.json()["request"]["requires_hr_approval"] is False

            # HR1 received leave_submitted notification
            async with get_session() as session:
                notifs = (
                    await session.execute(
                        select(Notification).where(
                            Notification.user_id == people.hr.id,
                            Notification.dedup_key == f"leave_submitted:{rid1}:{people.hr.employee_id}",
                        )
                    )
                ).scalars().all()
                assert len(notifs) == 1

            # Employee self-approval rejected (403)
            self_app = await client.post(
                f"/api/v1/leaves/requests/{rid1}/approve",
                headers={"Authorization": f"Bearer {tok_emp}"},
                json={"confirmed": True},
            )
            assert self_app.status_code == 403

            # Unrelated HR (hr2) cannot bypass reporting manager HR1 at pending_manager
            unrel_hr = await client.post(
                f"/api/v1/leaves/requests/{rid1}/approve",
                headers={"Authorization": f"Bearer {tok_hr2}"},
                json={"confirmed": True},
            )
            assert unrel_hr.status_code == 400
            assert "reporting manager approval first" in unrel_hr.json()["detail"]

            # Unrelated Manager cannot approve
            unrel_mgr = await client.post(
                f"/api/v1/leaves/requests/{rid1}/approve",
                headers={"Authorization": f"Bearer {tok_omgr}"},
                json={"confirmed": True},
            )
            assert unrel_mgr.status_code == 403

            # Assigned HR1 previews & approves via REST
            prev1 = await client.post(
                "/api/v1/leaves/preview/decision",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={"action": "approve_leave", "request_id": rid1, "remarks": "Approved by HR manager"},
            )
            assert prev1.status_code == 200
            assert prev1.json()["ok"] is True
            assert prev1.json()["single_hr_warning"] is None

            app1 = await client.post(
                f"/api/v1/leaves/requests/{rid1}/approve",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={
                    "confirmed": True,
                    "confirmation_id": prev1.json()["confirmation_id"],
                    "expected_stage": "pending_manager",
                    "remarks": "Approved by HR manager",
                },
            )
            assert app1.status_code == 200
            assert app1.json()["finalized"] is True
            assert app1.json()["request"]["status"] == "approved"
            assert app1.json()["request"]["manager_decided_by"] == people.hr.employee_id
            assert app1.json()["balance"]["remaining_days"] == 10.0
            assert app1.json()["balance"]["reserved_days"] == 0.0

            # Duplicate approval fails without double deduction
            dup = await client.post(
                f"/api/v1/leaves/requests/{rid1}/approve",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={"confirmed": True},
            )
            assert dup.status_code == 400

            # Second request: rejection via MCP releases reserved days cleanly
            sub2 = await client.post(
                "/api/v1/leaves/requests",
                headers={"Authorization": f"Bearer {tok_emp}"},
                json={"leave_type": "EL", "start_date": "2027-02-08", "end_date": "2027-02-09", "confirmed": True},
            )
            assert sub2.status_code == 200
            rid2 = sub2.json()["request"]["request_id"]
            assert sub2.json()["balance"]["reserved_days"] == 2.0

            rej_prep = await prepare_leave_decision(
                people.hr.id, action="reject_leave", request_id=rid2, remarks="Sprint release"
            )
            assert rej_prep["ok"] is True
            rej_res = (
                await mcp_client.call_tool(
                    "reject_leave",
                    _actor(people.hr),
                    request_id=rid2,
                    reason="Sprint release",
                    expected_stage="pending_manager",
                    confirmation_id=rej_prep["confirmation_id"],
                )
            )["result"]
            assert rej_res["rejected"] is True
            assert rej_res["request"]["status"] == "rejected"
            assert rej_res["balance"]["remaining_days"] == 10.0
            assert rej_res["balance"]["reserved_days"] == 0.0

            # Pre-existing pending request equivalent to LV-27006 (already in DB under HR reporting manager)
            legacy_rid = f"LV-LEG-{people.tag[:6]}"
            async with get_session() as session:
                bal = (
                    await session.execute(
                        select(LeaveBalance).where(
                            LeaveBalance.employee_id == emp.employee_id,
                            LeaveBalance.leave_year == 2027,
                            LeaveBalance.leave_type == "CL",
                        )
                    )
                ).scalar_one()
                bal.reserved_days = 1.0
                session.add(
                    LeaveRequest(
                        request_id=legacy_rid,
                        employee_id=emp.employee_id,
                        manager_id=people.hr.employee_id,
                        leave_type="CL",
                        start_date=date(2027, 2, 15),
                        end_date=date(2027, 2, 15),
                        working_days=1.0,
                        reason="Personal",
                        status="pending",
                        requires_hr_approval=False,
                        approval_stage="pending_manager",
                        submitted_date=date(2027, 1, 8),
                    )
                )

            legacy_app = await client.post(
                f"/api/v1/leaves/requests/{legacy_rid}/approve",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={"confirmed": True, "remarks": "Unblocked legacy HR-manager request"},
            )
            assert legacy_app.status_code == 200
            assert legacy_app.json()["request"]["status"] == "approved"
            assert legacy_app.json()["balance"]["remaining_days"] == 5.0
            assert legacy_app.json()["balance"]["reserved_days"] == 0.0
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_two_stage_single_hr_alert_and_independent_second_hr_completion(people, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from app.main import app

    disabled_other_hr_ids = []
    try:
        emp = await _onboard_under(people, people.eng1, people.hr.employee_id, el_rem=15.0, monkeypatch=monkeypatch)

        # Temporarily ensure people.hr is the ONLY active HR user in ekc_test
        async with get_session() as session:
            other_hrs = (
                await session.execute(
                    select(User).where(
                        User.role == "hr",
                        User.is_active.is_(True),
                        User.id != people.hr.id,
                    )
                )
            ).scalars().all()
            for u in other_hrs:
                disabled_other_hr_ids.append(u.id)
                u.is_active = False

        tok_emp = create_access_token(emp)
        tok_hr1 = create_access_token(people.hr)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Submit 6-working-day EL (>5 days => requires_hr_approval=True)
            sub = await client.post(
                "/api/v1/leaves/requests",
                headers={"Authorization": f"Bearer {tok_emp}"},
                json={"leave_type": "EL", "start_date": "2027-02-01", "end_date": "2027-02-08", "confirmed": True},
            )
            assert sub.status_code == 200
            rid = sub.json()["request"]["request_id"]
            assert sub.json()["request"]["requires_hr_approval"] is True
            assert sub.json()["request"]["approval_stage"] == "pending_manager"

            # Preview detects Single-HR condition before completing Stage 1
            prep = await client.post(
                "/api/v1/leaves/preview/decision",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={"action": "approve_leave", "request_id": rid},
            )
            assert prep.status_code == 200
            pdata = prep.json()
            assert pdata["ok"] is True
            assert pdata["single_hr_warning"] == SINGLE_HR_WARNING
            assert SINGLE_HR_WARNING in pdata["preview_text"]

            # Confirm Stage 1 -> advances to pending_hr, stays pending, no self-notification for Stage 2
            stage1 = await client.post(
                f"/api/v1/leaves/requests/{rid}/approve",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={
                    "confirmed": True,
                    "confirmation_id": pdata["confirmation_id"],
                    "expected_stage": "pending_manager",
                },
            )
            assert stage1.status_code == 200
            s1 = stage1.json()
            assert s1["finalized"] is False
            assert s1["request"]["status"] == "pending"
            assert s1["request"]["approval_stage"] == "pending_hr"
            assert s1["request"]["manager_decided_by"] == people.hr.employee_id
            assert s1["other_hr_notified"] == 0
            assert s1["awaiting_second_hr"] is True
            assert s1["single_hr_warning"] == SINGLE_HR_WARNING
            # Balance must remain reserved, not deducted
            assert s1["balance"]["remaining_days"] == 15.0
            assert s1["balance"]["reserved_days"] == 6.0

            # Team requests endpoint reports other_active_hr_available = False
            q_single = await client.get(
                "/api/v1/leaves/team-requests",
                headers={"Authorization": f"Bearer {tok_hr1}"},
            )
            assert q_single.status_code == 200
            assert q_single.json()["other_active_hr_available"] is False

            # Stage 1 HR cannot approve OR reject Stage 2 (same-person dual approval blocked)
            dual_app = await client.post(
                f"/api/v1/leaves/requests/{rid}/approve",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={"confirmed": True},
            )
            assert dual_app.status_code == 400
            assert "cannot satisfy both manager and HR stages" in dual_app.json()["detail"]

            dual_rej = await client.post(
                f"/api/v1/leaves/requests/{rid}/reject",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={"confirmed": True, "reason": "Self reject stage 2"},
            )
            assert dual_rej.status_code == 403
            assert "already approved Stage 1" in dual_rej.json()["detail"]

            # Also verify no leave_stage_hr notification was created for HR1
            async with get_session() as session:
                self_hr_notifs = (
                    await session.execute(
                        select(Notification).where(
                            Notification.user_id == people.hr.id,
                            Notification.kind == "leave_stage_hr",
                            Notification.dedup_key == f"leave_stage_hr:{rid}:{people.hr.employee_id}",
                        )
                    )
                ).scalars().all()
                assert self_hr_notifs == []

            # Now a second eligible active HR reviewer becomes available
            hr2 = await create_user(
                name=f"SecondHR {people.tag}",
                email=f"secondhr.{people.tag}@test.io",
                password_hash="x",
                role="hr",
                department="HR",
            )
            tok_hr2 = create_access_token(hr2)
            q_two = await client.get(
                "/api/v1/leaves/team-requests",
                headers={"Authorization": f"Bearer {tok_hr2}"},
            )
            assert q_two.status_code == 200
            assert q_two.json()["other_active_hr_available"] is True

            # Second HR approves Stage 2 via MCP tool -> finalized!
            p_stage2 = await prepare_leave_decision(hr2.id, action="approve_leave", request_id=rid, remarks="HR verified")
            assert p_stage2["ok"] is True
            assert p_stage2["preview"]["expected_stage"] == "pending_hr"
            stage2 = (
                await mcp_client.call_tool(
                    "approve_leave",
                    _actor(hr2),
                    request_id=rid,
                    remarks="HR verified",
                    expected_stage="pending_hr",
                    confirmation_id=p_stage2["confirmation_id"],
                )
            )["result"]
            assert stage2["finalized"] is True
            assert stage2["request"]["status"] == "approved"
            assert stage2["request"]["approval_stage"] == "completed"
            assert stage2["request"]["hr_decided_by"] == hr2.employee_id
            assert stage2["balance"]["remaining_days"] == 9.0
            assert stage2["balance"]["reserved_days"] == 0.0
    finally:
        if disabled_other_hr_ids:
            async with get_session() as session:
                rows = (
                    await session.execute(select(User).where(User.id.in_(disabled_other_hr_ids)))
                ).scalars().all()
                for u in rows:
                    u.is_active = True
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_two_stage_notifies_only_other_hr_and_cancellation_auth(people, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from app.main import app

    try:
        emp_hr = await _onboard_under(people, people.eng1, people.hr.employee_id, el_rem=15.0, monkeypatch=monkeypatch)
        emp_mgr = await _onboard_under(people, people.eng2, people.mgr.employee_id, el_rem=10.0, monkeypatch=monkeypatch)

        hr2 = await create_user(
            name=f"HR2B {people.tag}",
            email=f"hr2b.{people.tag}@test.io",
            password_hash="x",
            role="hr",
            department="HR",
        )
        other_mgr = await create_user(
            name=f"Mgr2B {people.tag}",
            email=f"mgr2b.{people.tag}@test.io",
            password_hash="x",
            role="manager",
            department=f"Sales{people.tag}",
        )
        tok_emp_hr = create_access_token(emp_hr)
        tok_emp_mgr = create_access_token(emp_mgr)
        tok_hr1 = create_access_token(people.hr)
        tok_hr2 = create_access_token(hr2)
        tok_mgr = create_access_token(people.mgr)
        tok_omgr = create_access_token(other_mgr)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. With hr2 already active, Stage 1 by hr1 has NO single_hr_warning and notifies hr2 (not hr1)
            sub = await client.post(
                "/api/v1/leaves/requests",
                headers={"Authorization": f"Bearer {tok_emp_hr}"},
                json={"leave_type": "EL", "start_date": "2027-02-01", "end_date": "2027-02-08", "confirmed": True},
            )
            assert sub.status_code == 200
            rid = sub.json()["request"]["request_id"]

            prep = await prepare_leave_decision(people.hr.id, action="approve_leave", request_id=rid)
            assert prep["single_hr_warning"] is None
            res1 = await approve_leave_tx(
                people.hr, request_id=rid, expected_stage="pending_manager", confirmation_id=prep["confirmation_id"]
            )
            assert res1["other_hr_notified"] >= 1
            assert "single_hr_warning" not in res1

            async with get_session() as session:
                hr1_n = (
                    await session.execute(
                        select(Notification).where(
                            Notification.user_id == people.hr.id,
                            Notification.dedup_key == f"leave_stage_hr:{rid}:{people.hr.employee_id}",
                        )
                    )
                ).scalars().all()
                hr2_n = (
                    await session.execute(
                        select(Notification).where(
                            Notification.user_id == hr2.id,
                            Notification.dedup_key == f"leave_stage_hr:{rid}:{hr2.employee_id}",
                        )
                    )
                ).scalars().all()
                assert len(hr1_n) == 0
                assert len(hr2_n) == 1

            # 2. Cancellation auth when reporting manager is HR1
            sub_hr = await client.post(
                "/api/v1/leaves/requests",
                headers={"Authorization": f"Bearer {tok_emp_hr}"},
                json={"leave_type": "EL", "start_date": "2027-03-08", "end_date": "2027-03-09", "confirmed": True},
            )
            rid_hr = sub_hr.json()["request"]["request_id"]
            assert (
                await client.post(
                    f"/api/v1/leaves/requests/{rid_hr}/approve",
                    headers={"Authorization": f"Bearer {tok_hr1}"},
                    json={"confirmed": True},
                )
            ).status_code == 200
            assert (
                await client.post(
                    f"/api/v1/leaves/requests/{rid_hr}/cancel",
                    headers={"Authorization": f"Bearer {tok_emp_hr}"},
                    json={"confirmed": True, "reason": "Plans changed"},
                )
            ).status_code == 200

            # Unrelated HR (hr2) and unrelated manager cannot approve cancellation for emp_hr
            assert (
                await client.post(
                    f"/api/v1/leaves/requests/{rid_hr}/approve",
                    headers={"Authorization": f"Bearer {tok_hr2}"},
                    json={"confirmed": True},
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"/api/v1/leaves/requests/{rid_hr}/approve",
                    headers={"Authorization": f"Bearer {tok_omgr}"},
                    json={"confirmed": True},
                )
            ).status_code == 403

            # Assigned HR1 approves cancellation -> balance restored
            c_ok = await client.post(
                f"/api/v1/leaves/requests/{rid_hr}/approve",
                headers={"Authorization": f"Bearer {tok_hr1}"},
                json={"confirmed": True},
            )
            assert c_ok.status_code == 200
            assert c_ok.json()["request"]["status"] == "cancelled"
            assert c_ok.json()["balance"]["remaining_days"] == 15.0

            # 3. Cancellation auth when reporting manager is normal Manager (people.mgr)
            sub_m = await client.post(
                "/api/v1/leaves/requests",
                headers={"Authorization": f"Bearer {tok_emp_mgr}"},
                json={"leave_type": "EL", "start_date": "2027-03-15", "end_date": "2027-03-16", "confirmed": True},
            )
            rid_m = sub_m.json()["request"]["request_id"]
            assert (
                await client.post(
                    f"/api/v1/leaves/requests/{rid_m}/approve",
                    headers={"Authorization": f"Bearer {tok_mgr}"},
                    json={"confirmed": True},
                )
            ).status_code == 200
            assert (
                await client.post(
                    f"/api/v1/leaves/requests/{rid_m}/cancel",
                    headers={"Authorization": f"Bearer {tok_emp_mgr}"},
                    json={"confirmed": True},
                )
            ).status_code == 200

            # Unrelated HR1 cannot approve cancellation for normal Manager's direct report
            assert (
                await client.post(
                    f"/api/v1/leaves/requests/{rid_m}/approve",
                    headers={"Authorization": f"Bearer {tok_hr1}"},
                    json={"confirmed": True},
                )
            ).status_code == 403

            # Normal manager approves cancellation
            assert (
                await client.post(
                    f"/api/v1/leaves/requests/{rid_m}/approve",
                    headers={"Authorization": f"Bearer {tok_mgr}"},
                    json={"confirmed": True},
                )
            ).status_code == 200
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_wfh_remains_readonly_eligibility(people, monkeypatch):
    from mcp_server.server import WRITE_TOOLS

    assert "approve_wfh" not in WRITE_TOOLS
    assert "reject_wfh" not in WRITE_TOOLS
    assert "apply_wfh" not in WRITE_TOOLS
    assert WRITE_TOOLS == {"assign_task", "update_task", "apply_leave", "approve_leave", "reject_leave", "cancel_leave"}

    emp = await _onboard_under(people, people.eng1, people.hr.employee_id, el_rem=10.0, monkeypatch=monkeypatch)
    try:
        res = await evaluate_wfh_eligibility(_actor(emp), start_date="2027-01-18")
        assert res["eligibility_status"] in ("eligible_to_apply", "conditionally_eligible", "not_eligible")
    finally:
        from app.config import get_settings

        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()
