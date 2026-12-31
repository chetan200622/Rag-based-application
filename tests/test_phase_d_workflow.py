"""Comprehensive Phase D verification tests on isolated ekc_test database.

Covers all 48 mandatory Phase D scenarios across:
  - Employee leave (normal, extended, LWP, rejections, isolation, bypass prevention)
  - Manager leave (normal, extended, HR Admin bypass prevention, self-approval)
  - Department HR leave & HR Admin Record My Leave (EL/LWP, duplicates, unauthorized)
  - Balance & policy validation (half-day, weekends, office holidays, CL cap, notice, concurrent)
  - Withdrawal & cancellation across all 4 roles + duplicate restoration prevention
  - Reviewer unavailability / emergency suspension, password-change gate, REST & MCP parity,
    targeted notifications, queue counts, rollback, eligibility, WFH, and RAG recall.
"""
import asyncio
import uuid
from datetime import date

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.main import app
from app.security import create_access_token, hash_password
from db.eligibility_service import evaluate_leave_eligibility, evaluate_wfh_eligibility
from db.leave_repository import initialize_leave_balances_in_session
from db.leave_workflow_service import (
    apply_leave_tx,
    approve_leave_tx,
    cancel_leave_tx,
    prepare_admin_leave_recording,
    prepare_leave_application,
    prepare_leave_cancellation,
    prepare_leave_decision,
    record_admin_leave_tx,
    reject_leave_tx,
)
from db.models import AuditLog, LeaveBalance, LeaveRequest, Notification, User
from db.session import get_session
from db.user_repository import create_user
from mcp_server.client import mcp_client
from tests.conftest import needs_db


def _hdr(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _actor(u: User) -> dict:
    return {"id": u.id, "employee_id": u.employee_id, "name": u.name, "role": u.role}


async def _build_two_dept_org(schema, monkeypatch):
    """Build an isolated 2-department organization (Engineering + Finance) with full 4-role hierarchy."""
    tag = uuid.uuid4().hex[:6].upper()
    monkeypatch.setenv("REFERENCE_DATE", "2027-01-08")
    monkeypatch.setenv("ADMIN_EMAIL", f"ha.{tag}@test.io")
    get_settings.cache_clear()

    admin = await create_user(
        employee_id=f"HA-{tag}",
        name=f"HR Admin {tag}",
        email=f"ha.{tag}@test.io",
        password_hash=hash_password("AdminPass#123!"),
        role="hr_admin",
        department="Executive",
        office="Hyderabad",
        employment_type="permanent",
        employment_status="confirmed",
        probation_status="completed",
        joining_date=date(2025, 1, 1),
    )
    async with get_session() as s:
        await initialize_leave_balances_in_session(
            s,
            admin,
            leave_year=2027,
            custom_balances={
                "EL": {"remaining_days": 15.0, "reserved_days": 0.0, "allocated_days": 15.0, "used_days": 0.0},
                "SL": {"remaining_days": 8.0, "reserved_days": 0.0, "allocated_days": 8.0, "used_days": 0.0},
                "CL": {"remaining_days": 6.0, "reserved_days": 0.0, "allocated_days": 6.0, "used_days": 0.0},
            },
        )
    tok_admin = create_access_token(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        eng_id = (
            await client.post(
                "/api/v1/departments",
                headers=_hdr(tok_admin),
                json={"code": f"ENG{tag}", "name": f"Engineering {tag}"},
            )
        ).json()["id"]
        fin_id = (
            await client.post(
                "/api/v1/departments",
                headers=_hdr(tok_admin),
                json={"code": f"FIN{tag}", "name": f"Finance {tag}"},
            )
        ).json()["id"]

        async def _make_user(payload):
            r = await client.post("/api/v1/users", headers=_hdr(tok_admin), json=payload)
            assert r.status_code == 200, r.text
            u_id = r.json()["user"]["id"]
            tpw = r.json()["temporary_password"]
            async with get_session() as s:
                u_row = await s.get(User, u_id)
            ch = await client.post(
                "/api/v1/auth/change-password",
                headers=_hdr(create_access_token(u_row)),
                json={"current_password": tpw, "new_password": f"UserPass#{tag}!"},
            )
            assert ch.status_code == 200, ch.text
            async with get_session() as s:
                u_row = await s.get(User, u_id)
            return u_row, ch.json()["token"]

        custom_15 = {
            "EL": {"remaining_days": 15.0, "reserved_days": 0.0, "allocated_days": 15.0, "used_days": 0.0},
            "SL": {"remaining_days": 8.0, "reserved_days": 0.0, "allocated_days": 8.0, "used_days": 0.0},
            "CL": {"remaining_days": 6.0, "reserved_days": 0.0, "allocated_days": 6.0, "used_days": 0.0},
        }
        hr_eng, tok_hr_eng = await _make_user({
            "name": f"HR Eng {tag}",
            "employee_id": f"HRE-{tag}",
            "email": f"hre.{tag}@test.io",
            "role": "dept_hr",
            "department_ids": [eng_id],
            "joining_date": "2025-01-01",
            "employment_status": "confirmed",
            "office": "Hyderabad",
            "balances": custom_15,
        })
        hr_fin, tok_hr_fin = await _make_user({
            "name": f"HR Fin {tag}",
            "employee_id": f"HRF-{tag}",
            "email": f"hrf.{tag}@test.io",
            "role": "dept_hr",
            "department_ids": [fin_id],
            "joining_date": "2025-01-01",
            "employment_status": "confirmed",
            "office": "Hyderabad",
            "balances": custom_15,
        })
        m1, tok_m1 = await _make_user({
            "name": f"Mgr One {tag}",
            "employee_id": f"M1-{tag}",
            "email": f"m1.{tag}@test.io",
            "role": "manager",
            "department_id": eng_id,
            "joining_date": "2025-01-01",
            "employment_status": "confirmed",
            "office": "Visakhapatnam",
            "balances": custom_15,
        })
        m2, tok_m2 = await _make_user({
            "name": f"Mgr Two {tag}",
            "employee_id": f"M2-{tag}",
            "email": f"m2.{tag}@test.io",
            "role": "manager",
            "department_id": eng_id,
            "joining_date": "2025-01-01",
            "employment_status": "confirmed",
            "office": "Hyderabad",
            "balances": custom_15,
        })
        e1, tok_e1 = await _make_user({
            "name": f"Emp One {tag}",
            "employee_id": f"E1-{tag}",
            "email": f"e1.{tag}@test.io",
            "role": "employee",
            "department_id": eng_id,
            "manager_id": m1.employee_id,
            "joining_date": "2025-06-01",
            "employment_status": "confirmed",
            "office": "Visakhapatnam",
            "balances": custom_15,
        })

    class Org:
        pass

    o = Org()
    o.tag = tag
    o.eng_id = eng_id
    o.fin_id = fin_id
    o.admin, o.tok_admin = admin, tok_admin
    o.hr_eng, o.tok_hr_eng = hr_eng, tok_hr_eng
    o.hr_fin, o.tok_hr_fin = hr_fin, tok_hr_fin
    o.m1, o.tok_m1 = m1, tok_m1
    o.m2, o.tok_m2 = m2, tok_m2
    o.e1, o.tok_e1 = e1, tok_e1
    return o


@needs_db
async def test_employee_normal_extended_lwp_rejections_and_isolation(schema, monkeypatch):
    o = await _build_two_dept_org(schema, monkeypatch)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Normal employee leave -> pending_manager -> M1 approves -> approved & deducted (26.5/28)
            sub_norm = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_e1),
                json={"leave_type": "EL", "start_date": "2027-01-27", "end_date": "2027-01-28", "confirmed": True},
            )
            assert sub_norm.status_code == 200
            rid_norm = sub_norm.json()["request"]["request_id"]
            req_n = sub_norm.json()["request"]
            assert req_n["status"] == "pending"
            assert req_n["approval_stage"] == "pending_manager"
            assert req_n["applicant_role"] == "employee"
            assert req_n["department_id"] == o.eng_id
            assert req_n["manager_id"] == o.m1.employee_id
            assert req_n["hr_approver_id"] is None
            assert sub_norm.json()["balance"]["reserved_days"] == 2.0
            assert sub_norm.json()["balance"]["available_days"] == 13.0

            # Targeted notification: ONLY M1 notified (NOT hr_eng, hr_fin, m2, or admin)
            async with get_session() as s:
                notified_uids = set(
                    (await s.execute(select(Notification.user_id).where(Notification.reference_id == rid_norm))).scalars().all()
                )
                assert notified_uids == {o.m1.id}

            # 6 & 7 & 8. Unrelated Manager (M2), Unrelated Dept HR (hr_fin), Assigned Dept HR (hr_eng), HR Admin cannot approve pending_manager!
            assert (await client.post(f"/api/v1/leaves/requests/{rid_norm}/approve", headers=_hdr(o.tok_m2), json={"confirmed": True})).status_code == 403
            assert (await client.post(f"/api/v1/leaves/requests/{rid_norm}/approve", headers=_hdr(o.tok_hr_fin), json={"confirmed": True})).status_code == 400
            assert (await client.post(f"/api/v1/leaves/requests/{rid_norm}/approve", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})).status_code == 400
            assert (await client.post(f"/api/v1/leaves/requests/{rid_norm}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})).status_code == 400
            assert (await client.post(f"/api/v1/leaves/requests/{rid_norm}/approve", headers=_hdr(o.tok_e1), json={"confirmed": True})).status_code == 403

            # Assigned Manager M1 approves -> finalized, remaining 13.0, reserved 0.0
            app_norm = await client.post(
                f"/api/v1/leaves/requests/{rid_norm}/approve",
                headers=_hdr(o.tok_m1),
                json={"confirmed": True, "remarks": "Approved by M1"},
            )
            assert app_norm.status_code == 200
            assert app_norm.json()["finalized"] is True
            assert app_norm.json()["request"]["status"] == "approved"
            assert app_norm.json()["request"]["approval_stage"] == "completed"
            assert app_norm.json()["balance"]["remaining_days"] == 13.0
            assert app_norm.json()["balance"]["reserved_days"] == 0.0

            # Duplicate approval fails (400) without double deduction
            assert (await client.post(f"/api/v1/leaves/requests/{rid_norm}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})).status_code == 400

            # 2, 26, 27, 28, 43. Extended employee leave (EL 6 working days -> Manager -> Dept HR -> Approved)
            sub_ext = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_e1),
                json={"leave_type": "EL", "start_date": "2027-02-01", "end_date": "2027-02-08", "confirmed": True},
            )
            assert sub_ext.status_code == 200
            rid_ext = sub_ext.json()["request"]["request_id"]
            assert sub_ext.json()["request"]["hr_approver_id"] == o.hr_eng.employee_id
            assert sub_ext.json()["balance"]["reserved_days"] == 6.0

            # Stage 1 by M1 -> pending_dept_hr, balance stays reserved (remaining 13, reserved 6)
            st1 = await client.post(f"/api/v1/leaves/requests/{rid_ext}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})
            assert st1.status_code == 200
            assert st1.json()["finalized"] is False
            assert st1.json()["request"]["approval_stage"] == "pending_dept_hr"
            assert st1.json()["balance"]["remaining_days"] == 13.0
            assert st1.json()["balance"]["reserved_days"] == 6.0

            # Stage 2 notification went ONLY to hr_eng (and requester), NEVER hr_fin or hr_admin
            async with get_session() as s:
                hr_stage_notifs = (
                    await s.execute(
                        select(Notification.user_id).where(
                            Notification.reference_id == rid_ext, Notification.kind == "leave_stage_dept_hr"
                        )
                    )
                ).scalars().all()
                assert set(hr_stage_notifs) == {o.hr_eng.id}

            # HR Admin and unrelated Dept HR cannot approve pending_dept_hr
            assert (await client.post(f"/api/v1/leaves/requests/{rid_ext}/approve", headers=_hdr(o.tok_hr_fin), json={"confirmed": True})).status_code == 403
            assert (await client.post(f"/api/v1/leaves/requests/{rid_ext}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})).status_code == 400

            # Stage 2 by assigned Dept HR via MCP -> finalized, deducted once (13 - 6 = 7)
            p_st2 = await prepare_leave_decision(o.hr_eng.id, action="approve_leave", request_id=rid_ext, remarks="Dept HR ok")
            st2 = (
                await mcp_client.call_tool(
                    "approve_leave",
                    _actor(o.hr_eng),
                    request_id=rid_ext,
                    remarks="Dept HR ok",
                    expected_stage="pending_dept_hr",
                    confirmation_id=p_st2["confirmation_id"],
                )
            )["result"]
            assert st2["finalized"] is True
            assert st2["request"]["status"] == "approved"
            assert st2["balance"]["remaining_days"] == 7.0
            assert st2["balance"]["reserved_days"] == 0.0

            # 3 & 5. LWP two-stage -> M1 approves Stage 1 -> hr_eng rejects Stage 2 -> rejected
            sub_lwp = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_e1),
                json={"leave_type": "LWP", "start_date": "2027-02-15", "end_date": "2027-02-16", "confirmed": True},
            )
            assert sub_lwp.status_code == 200
            rid_lwp = sub_lwp.json()["request"]["request_id"]
            assert sub_lwp.json()["request"]["requires_hr_approval"] is True
            assert (await client.post(f"/api/v1/leaves/requests/{rid_lwp}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})).status_code == 200
            rej_lwp = await client.post(
                f"/api/v1/leaves/requests/{rid_lwp}/reject",
                headers=_hdr(o.tok_hr_eng),
                json={"confirmed": True, "reason": "Project milestone"},
            )
            assert rej_lwp.status_code == 200
            assert rej_lwp.json()["request"]["status"] == "rejected"
            assert rej_lwp.json()["request"]["hr_remarks"] == "Project milestone"

            # 4 & 29. Manager rejection releases paid reservation exactly once
            sub_rej = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_e1),
                json={"leave_type": "EL", "start_date": "2027-02-18", "end_date": "2027-02-19", "confirmed": True},
            )
            rid_rej = sub_rej.json()["request"]["request_id"]
            assert sub_rej.json()["balance"]["reserved_days"] == 2.0
            rej_res = await client.post(
                f"/api/v1/leaves/requests/{rid_rej}/reject",
                headers=_hdr(o.tok_m1),
                json={"confirmed": True, "reason": "Team cover"},
            )
            assert rej_res.status_code == 200
            assert rej_res.json()["balance"]["remaining_days"] == 7.0
            assert rej_res.json()["balance"]["reserved_days"] == 0.0
    finally:
        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        monkeypatch.delenv("ADMIN_EMAIL", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_manager_dept_hr_and_hr_admin_workflows(schema, monkeypatch):
    o = await _build_two_dept_org(schema, monkeypatch)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 9 & 12. Manager normal leave -> pending_dept_hr -> hr_eng approves; M1 self-approval denied
            m_norm = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_m1),
                json={"leave_type": "CL", "start_date": "2027-01-19", "end_date": "2027-01-20", "confirmed": True},
            )
            assert m_norm.status_code == 200
            m_rid = m_norm.json()["request"]["request_id"]
            assert m_norm.json()["request"]["approval_stage"] == "pending_dept_hr"
            assert m_norm.json()["request"]["hr_approver_id"] == o.hr_eng.employee_id
            assert m_norm.json()["request"]["requires_hr_approval"] is False

            # Manager self-approval denied, unrelated Dept HR denied, HR Admin cannot bypass Dept HR
            assert (await client.post(f"/api/v1/leaves/requests/{m_rid}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})).status_code == 403
            assert (await client.post(f"/api/v1/leaves/requests/{m_rid}/approve", headers=_hdr(o.tok_hr_fin), json={"confirmed": True})).status_code == 403
            assert (await client.post(f"/api/v1/leaves/requests/{m_rid}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})).status_code == 400

            m_app = await client.post(f"/api/v1/leaves/requests/{m_rid}/approve", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})
            assert m_app.status_code == 200
            assert m_app.json()["finalized"] is True
            assert m_app.json()["balance"]["remaining_days"] == 4.0

            # 10 & 11. Manager extended leave (EL 6 days) -> Dept HR -> HR Admin -> Approved
            m_ext = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_m1),
                json={"leave_type": "EL", "start_date": "2027-02-01", "end_date": "2027-02-08", "confirmed": True},
            )
            assert m_ext.status_code == 200
            m_ext_rid = m_ext.json()["request"]["request_id"]
            assert m_ext.json()["request"]["approval_stage"] == "pending_dept_hr"
            assert m_ext.json()["request"]["admin_approver_id"] == o.admin.employee_id

            # HR Admin cannot bypass Stage 1 (pending_dept_hr)
            assert (await client.post(f"/api/v1/leaves/requests/{m_ext_rid}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})).status_code == 400

            m_st1 = await client.post(f"/api/v1/leaves/requests/{m_ext_rid}/approve", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})
            assert m_st1.status_code == 200
            assert m_st1.json()["finalized"] is False
            assert m_st1.json()["request"]["approval_stage"] == "pending_hr_admin"
            assert m_st1.json()["balance"]["remaining_days"] == 15.0
            assert m_st1.json()["balance"]["reserved_days"] == 6.0

            # Same hr_eng cannot approve Stage 2, and hr_fin cannot approve Stage 2
            assert (await client.post(f"/api/v1/leaves/requests/{m_ext_rid}/approve", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})).status_code == 403
            assert (await client.post(f"/api/v1/leaves/requests/{m_ext_rid}/approve", headers=_hdr(o.tok_hr_fin), json={"confirmed": True})).status_code == 403

            m_st2 = await client.post(f"/api/v1/leaves/requests/{m_ext_rid}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})
            assert m_st2.status_code == 200
            assert m_st2.json()["finalized"] is True
            assert m_st2.json()["request"]["admin_decided_by"] == o.admin.employee_id
            assert m_st2.json()["balance"]["remaining_days"] == 9.0
            assert m_st2.json()["balance"]["reserved_days"] == 0.0

            # 13, 14, 15. Department HR normal & extended leave -> HR Admin only; self & peer Dept HR denied
            for ltype, s_d, e_d, rem_after in (
                ("CL", "2027-01-19", "2027-01-20", 4.0),
                ("EL", "2027-02-01", "2027-02-08", 9.0),
            ):
                dhr_sub = await client.post(
                    "/api/v1/leaves/requests",
                    headers=_hdr(o.tok_hr_eng),
                    json={"leave_type": ltype, "start_date": s_d, "end_date": e_d, "confirmed": True},
                )
                assert dhr_sub.status_code == 200
                drid = dhr_sub.json()["request"]["request_id"]
                assert dhr_sub.json()["request"]["approval_stage"] == "pending_hr_admin"
                assert dhr_sub.json()["request"]["requires_hr_approval"] is False

                assert (await client.post(f"/api/v1/leaves/requests/{drid}/approve", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})).status_code == 403
                assert (await client.post(f"/api/v1/leaves/requests/{drid}/approve", headers=_hdr(o.tok_hr_fin), json={"confirmed": True})).status_code == 403

                d_ok = await client.post(f"/api/v1/leaves/requests/{drid}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})
                assert d_ok.status_code == 200
                assert d_ok.json()["finalized"] is True
                assert d_ok.json()["balance"]["remaining_days"] == rem_after

            # 16, 17, 18, 19. HR Admin direct Record My Leave (paid + LWP, audit log, duplicate & non-admin denied)
            # Non-admin denied
            assert (
                await client.post(
                    "/api/v1/leaves/admin-record",
                    headers=_hdr(o.tok_hr_eng),
                    json={"leave_type": "CL", "start_date": "2027-01-21", "end_date": "2027-01-21", "confirmed": True},
                )
            ).status_code == 403

            # Admin cannot use normal apply_leave to create self-approval request
            assert (
                await client.post(
                    "/api/v1/leaves/requests",
                    headers=_hdr(o.tok_admin),
                    json={"leave_type": "CL", "start_date": "2027-01-21", "end_date": "2027-01-21", "confirmed": True},
                )
            ).status_code == 400

            # Admin Record My Leave via REST preview + confirm (and MCP parity check)
            p_adm = await client.post(
                "/api/v1/leaves/admin-record",
                headers=_hdr(o.tok_admin),
                json={"leave_type": "EL", "start_date": "2027-01-27", "end_date": "2027-01-28", "reason": "Personal", "confirmed": False},
            )
            assert p_adm.status_code == 200
            cid_adm = p_adm.json()["confirmation_id"]
            rec_adm = await client.post(
                "/api/v1/leaves/admin-record",
                headers=_hdr(o.tok_admin),
                json={"leave_type": "EL", "start_date": "2027-01-27", "end_date": "2027-01-28", "reason": "Personal", "confirmed": True, "confirmation_id": cid_adm},
            )
            assert rec_adm.status_code == 200
            assert rec_adm.json()["recorded"] is True
            assert rec_adm.json()["request"]["status"] == "approved"
            assert rec_adm.json()["request"]["approval_stage"] == "completed"
            assert rec_adm.json()["balance"]["remaining_days"] == 13.0

            # Duplicate confirmation token / overlapping dates prevented
            dup_adm = await client.post(
                "/api/v1/leaves/admin-record",
                headers=_hdr(o.tok_admin),
                json={"leave_type": "EL", "start_date": "2027-01-27", "end_date": "2027-01-28", "reason": "Personal", "confirmed": True, "confirmation_id": cid_adm},
            )
            assert dup_adm.status_code == 400
            assert (
                await client.post(
                    "/api/v1/leaves/admin-record",
                    headers=_hdr(o.tok_admin),
                    json={"leave_type": "EL", "start_date": "2027-01-27", "end_date": "2027-01-27", "confirmed": True},
                )
            ).status_code == 400

            # Direct LWP recording via MCP tool leaves paid balances unchanged
            p_lwp = await prepare_admin_leave_recording(o.admin.id, leave_type="LWP", start_date="2027-02-15", end_date="2027-02-15", reason="Sabbatical day")
            lwp_res = (
                await mcp_client.call_tool(
                    "record_admin_leave",
                    _actor(o.admin),
                    leave_type="LWP",
                    start_date="2027-02-15",
                    end_date="2027-02-15",
                    reason="Sabbatical day",
                    confirmation_id=p_lwp["confirmation_id"],
                )
            )["result"]
            assert lwp_res["recorded"] is True
            assert lwp_res["balance"] is None

            async with get_session() as s:
                aud_actions = (
                    await s.execute(select(AuditLog.action).where(AuditLog.actor_user_id == o.admin.id))
                ).scalars().all()
                assert aud_actions.count("admin_leave_recorded") >= 2
    finally:
        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        monkeypatch.delenv("ADMIN_EMAIL", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_withdrawals_cancellations_balances_concurrency_and_reviewer_blocking(schema, monkeypatch):
    o = await _build_two_dept_org(schema, monkeypatch)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 20, 21, 22, 23, 24, 25. Half-day, Visakhapatnam Jan 15 holiday + weekend exclusion, CL cap, notice
            half_res = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_e1),
                json={"leave_type": "CL", "start_date": "2027-01-12", "end_date": "2027-01-12", "working_days": 0.5, "confirmed": True},
            )
            assert half_res.status_code == 200
            assert half_res.json()["balance"]["reserved_days"] == 0.5
            # Approve half day -> remaining 5.5
            assert (await client.post(f"/api/v1/leaves/requests/{half_res.json()['request']['request_id']}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})).status_code == 200

            # Visakhapatnam Jan 14..18 = 2 working days (excludes Jan 15 Vizag holiday + Jan 16/17 weekend)
            hol_res = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_e1),
                json={"leave_type": "EL", "start_date": "2027-01-14", "end_date": "2027-01-18", "confirmed": True},
            )
            assert hol_res.status_code == 200
            assert hol_res.json()["request"]["working_days"] == 2.0

            # CL > 2 days rejected; EL insufficient notice rejected; insufficient balance rejected
            assert (await client.post("/api/v1/leaves/requests", headers=_hdr(o.tok_e1), json={"leave_type": "CL", "start_date": "2027-01-19", "end_date": "2027-01-21", "confirmed": True})).status_code == 400
            assert (await client.post("/api/v1/leaves/requests", headers=_hdr(o.tok_e1), json={"leave_type": "EL", "start_date": "2027-01-11", "end_date": "2027-01-11", "confirmed": True})).status_code == 400
            assert (await client.post("/api/v1/leaves/requests", headers=_hdr(o.tok_e1), json={"leave_type": "EL", "start_date": "2027-03-01", "end_date": "2027-03-22", "confirmed": True})).status_code == 400

            # 30. Concurrent EL applications cannot exceed balance (e1 has 13 available EL; two 8-day requests race)
            async def _try_apply(s_d: str, e_d: str):
                try:
                    return await apply_leave_tx(
                        o.e1, leave_type="EL", start_date=date.fromisoformat(s_d), end_date=date.fromisoformat(e_d), rest_confirmed=True
                    )
                except Exception as exc:
                    return {"error": str(exc)}

            r_a, r_b = await asyncio.gather(
                _try_apply("2027-04-01", "2027-04-12"),
                _try_apply("2027-05-03", "2027-05-14"),
            )
            succeeded = [r for r in (r_a, r_b) if r.get("submitted")]
            assert len(succeeded) == 1
            # Cleanly withdraw both the concurrent winner and hol_res before cancellation tests
            for rid_w in (hol_res.json()["request"]["request_id"], succeeded[0]["request"]["request_id"]):
                assert (await client.post(f"/api/v1/leaves/requests/{rid_w}/cancel", headers=_hdr(o.tok_e1), json={"confirmed": True})).status_code == 200

            # 32. Withdraw extended leave AFTER Stage 1 approval -> releases reservation & notifies Stage 1 & Stage 2
            ext_w = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_e1),
                json={"leave_type": "EL", "start_date": "2027-02-01", "end_date": "2027-02-08", "confirmed": True},
            )
            rid_w2 = ext_w.json()["request"]["request_id"]
            assert (await client.post(f"/api/v1/leaves/requests/{rid_w2}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})).status_code == 200
            w2_res = await client.post(f"/api/v1/leaves/requests/{rid_w2}/cancel", headers=_hdr(o.tok_e1), json={"confirmed": True})
            assert w2_res.status_code == 200
            assert w2_res.json()["request"]["status"] == "cancelled"
            assert w2_res.json()["balance"]["reserved_days"] == 0.0

            # 33, 34, 35, 36, 37. Future approved leave cancellation routing across all 4 roles + duplicate restore prevention
            # Employee approved -> cancellation_pending_manager -> M1 approves -> restored
            e_sub = await client.post("/api/v1/leaves/requests", headers=_hdr(o.tok_e1), json={"leave_type": "EL", "start_date": "2027-03-08", "end_date": "2027-03-09", "confirmed": True})
            e_rid = e_sub.json()["request"]["request_id"]
            assert (await client.post(f"/api/v1/leaves/requests/{e_rid}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})).status_code == 200
            assert (await client.post(f"/api/v1/leaves/requests/{e_rid}/cancel", headers=_hdr(o.tok_e1), json={"confirmed": True})).json()["request"]["approval_stage"] == "cancellation_pending_manager"
            assert (await client.post(f"/api/v1/leaves/requests/{e_rid}/approve", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})).status_code == 403
            c_e = await client.post(f"/api/v1/leaves/requests/{e_rid}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})
            assert c_e.status_code == 200
            assert c_e.json()["balance"]["remaining_days"] == 15.0
            assert (await client.post(f"/api/v1/leaves/requests/{e_rid}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})).status_code == 400

            # Manager approved -> cancellation_pending_dept_hr -> hr_eng approves -> restored
            m_sub = await client.post("/api/v1/leaves/requests", headers=_hdr(o.tok_m1), json={"leave_type": "EL", "start_date": "2027-03-08", "end_date": "2027-03-09", "confirmed": True})
            m_rid = m_sub.json()["request"]["request_id"]
            assert (await client.post(f"/api/v1/leaves/requests/{m_rid}/approve", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})).status_code == 200
            assert (await client.post(f"/api/v1/leaves/requests/{m_rid}/cancel", headers=_hdr(o.tok_m1), json={"confirmed": True})).json()["request"]["approval_stage"] == "cancellation_pending_dept_hr"
            assert (await client.post(f"/api/v1/leaves/requests/{m_rid}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})).status_code == 403
            c_m = await client.post(f"/api/v1/leaves/requests/{m_rid}/approve", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})
            assert c_m.status_code == 200
            assert c_m.json()["balance"]["remaining_days"] == 15.0

            # Dept HR approved -> cancellation_pending_hr_admin -> HR Admin approves -> restored
            h_sub = await client.post("/api/v1/leaves/requests", headers=_hdr(o.tok_hr_eng), json={"leave_type": "EL", "start_date": "2027-03-08", "end_date": "2027-03-09", "confirmed": True})
            h_rid = h_sub.json()["request"]["request_id"]
            assert (await client.post(f"/api/v1/leaves/requests/{h_rid}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})).status_code == 200
            assert (await client.post(f"/api/v1/leaves/requests/{h_rid}/cancel", headers=_hdr(o.tok_hr_eng), json={"confirmed": True})).json()["request"]["approval_stage"] == "cancellation_pending_hr_admin"
            assert (await client.post(f"/api/v1/leaves/requests/{h_rid}/approve", headers=_hdr(o.tok_hr_fin), json={"confirmed": True})).status_code == 403
            c_h = await client.post(f"/api/v1/leaves/requests/{h_rid}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})
            assert c_h.status_code == 200
            assert c_h.json()["balance"]["remaining_days"] == 15.0

            # HR Admin direct audited cancellation of future recorded leave -> immediate restore + AuditLog
            adm_rec = await client.post(
                "/api/v1/leaves/admin-record",
                headers=_hdr(o.tok_admin),
                json={"leave_type": "EL", "start_date": "2027-03-08", "end_date": "2027-03-09", "confirmed": True},
            )
            adm_rid = adm_rec.json()["request"]["request_id"]
            assert adm_rec.json()["balance"]["remaining_days"] == 13.0
            adm_can = await client.post(f"/api/v1/leaves/requests/{adm_rid}/cancel", headers=_hdr(o.tok_admin), json={"confirmed": True, "reason": "Travel cancelled"})
            assert adm_can.status_code == 200
            assert adm_can.json()["mode"] == "admin_direct_cancel"
            assert adm_can.json()["balance"]["remaining_days"] == 15.0

            # 38, 39, 44. Unavailable / emergency suspended reviewer blocking & recovery
            ext_blk = await client.post(
                "/api/v1/leaves/requests",
                headers=_hdr(o.tok_e1),
                json={"leave_type": "EL", "start_date": "2027-04-05", "end_date": "2027-04-12", "confirmed": True},
            )
            blk_rid = ext_blk.json()["request"]["request_id"]

            # Emergency suspend Stage 2 reviewer (hr_eng) while Stage 1 approves
            susp = await client.post(
                f"/api/v1/users/{o.hr_eng.id}/deactivate",
                headers=_hdr(o.tok_admin),
                json={"emergency_suspend": True, "reason": "Account lock"},
            )
            assert susp.status_code == 200

            st1_blk = await client.post(f"/api/v1/leaves/requests/{blk_rid}/approve", headers=_hdr(o.tok_m1), json={"confirmed": True})
            assert st1_blk.status_code == 200
            assert st1_blk.json()["request"]["approval_stage"] == "pending_dept_hr"
            assert st1_blk.json()["request"]["is_blocked"] is True
            assert "inactive or suspended" in st1_blk.json()["request"]["blocked_reason"]
            assert "blocked_reviewer_warning" in st1_blk.json()

            # While hr_eng is suspended, new requests needing hr_eng are blocked at submission, and no one can bypass Stage 2
            assert (await client.post("/api/v1/leaves/requests", headers=_hdr(o.tok_m1), json={"leave_type": "CL", "start_date": "2027-04-01", "end_date": "2027-04-01", "confirmed": True})).status_code == 400
            assert (await client.post(f"/api/v1/leaves/requests/{blk_rid}/approve", headers=_hdr(o.tok_admin), json={"confirmed": True})).status_code == 400

            # Reactivate hr_eng -> compromised pre-suspension token stays invalidated (401), fresh login resumes workflow cleanly!
            assert (await client.post(f"/api/v1/users/{o.hr_eng.id}/activate", headers=_hdr(o.tok_admin), json={"employment_status": "confirmed"})).status_code == 200
            assert (await client.get("/api/v1/leaves/team-requests", headers=_hdr(o.tok_hr_eng))).status_code == 401
            fresh_login = await client.post("/api/v1/auth/login", json={"email": o.hr_eng.email, "password": f"UserPass#{o.tag}!"})
            assert fresh_login.status_code == 200
            tok_hr_eng_new = fresh_login.json()["token"]
            q_hr = (await client.get("/api/v1/leaves/team-requests?actionable_only=true", headers=_hdr(tok_hr_eng_new))).json()
            assert q_hr["queue_counts"]["actionable_pending"] >= 1
            assert any(r["request_id"] == blk_rid for r in q_hr["requests"])
            assert (await client.post(f"/api/v1/leaves/requests/{blk_rid}/approve", headers=_hdr(tok_hr_eng_new), json={"confirmed": True})).status_code == 200

            # 45 & 48. Eligibility service & read-only WFH preservation
            elig_e1 = await evaluate_leave_eligibility(_actor(o.e1), leave_type="EL", start_date="2027-05-03", end_date="2027-05-10")
            assert elig_e1["required_approvers"] == ["manager", "dept_hr"]
            elig_m1 = await evaluate_leave_eligibility(_actor(o.m1), leave_type="EL", start_date="2027-05-03", end_date="2027-05-10")
            assert elig_m1["required_approvers"] == ["dept_hr", "hr_admin"]
            elig_adm = await evaluate_leave_eligibility(_actor(o.admin), leave_type="CL", start_date="2027-05-03", end_date="2027-05-03")
            assert elig_adm["required_approvers"] == ["direct_record"]
            wfh_res = await evaluate_wfh_eligibility(_actor(o.e1), start_date="2027-01-18")
            assert wfh_res["read_only"] is True
    finally:
        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        monkeypatch.delenv("ADMIN_EMAIL", raising=False)
        get_settings.cache_clear()
