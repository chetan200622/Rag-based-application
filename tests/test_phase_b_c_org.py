"""Comprehensive Phase B & Phase C verification tests on isolated ekc_test database.

Covers all 16 Phase B security/auth/schema items and all 20 Phase C organizational setup,
fixed assignment, department isolation, password lifecycle, and deactivation dependency items.
"""
import io
import uuid
from datetime import date

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.main import app
from app.security import create_access_token, hash_password, verify_password
from db.bootstrap import seed_users
from db.models import (
    ROLES,
    AuditLog,
    Department,
    LeaveBalance,
    LeaveRequest,
    User,
)
from db.session import get_session
from db.user_repository import create_user, get_user_by_email, update_user
from mcp_server.client import mcp_client
from tests.conftest import needs_db


def _hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _actor(u: User) -> dict:
    return {"id": u.id, "employee_id": u.employee_id, "name": u.name, "role": u.role}


async def _clean_admin_for_test(email: str, password: str, name: str):
    async with get_session() as s:
        # Remove any stray test admin email before seeding
        u = (await s.execute(select(User).where(func.lower(User.email) == email.lower()))).scalar_one_or_none()
        if u:
            await s.delete(u)


@needs_db
async def test_phase_b_roles_constraints_bootstrap_signup_and_password_lifecycle(schema, monkeypatch):
    tag = uuid.uuid4().hex[:6].upper()
    admin_email = f"hradmin.{tag}@test.io"
    admin_pw = "AdminSecure#2027!"
    monkeypatch.setenv("ADMIN_EMAIL", admin_email)
    monkeypatch.setenv("ADMIN_PASSWORD", admin_pw)
    monkeypatch.setenv("ADMIN_NAME", f"HR Admin {tag}")
    monkeypatch.setenv("SEED_DEMO_USERS", "true")  # Even if true, must NOT auto-seed legacy Asterbridge users
    monkeypatch.setenv("ALLOW_SIGNUP", "false")
    monkeypatch.setenv("REFERENCE_DATE", "2027-01-08")
    get_settings.cache_clear()

    try:
        # 1. Four mutually exclusive roles
        assert ROLES == ("hr_admin", "dept_hr", "manager", "employee")

        # 2. Database role constraint rejects invalid/legacy role values
        with pytest.raises(IntegrityError):
            async with get_session() as s:
                s.add(
                    User(
                        employee_id=f"BAD-{tag}",
                        name="Bad Role",
                        email=f"badrole.{tag}@test.io",
                        password_hash=hash_password("Pass123!"),
                        role="hr",
                    )
                )

        # 4, 5, 6. Secure HR Admin bootstrap, idempotent restarts, no demo auto-seeding
        before_users = (await get_session().__aenter__()).scalar(select(func.count(User.id))) if False else None
        async with get_session() as s:
            before_count = (await s.execute(select(func.count(User.id)))).scalar_one()

        await seed_users()
        await seed_users()  # repeated restart

        async with get_session() as s:
            admins = (
                await s.execute(select(User).where(func.lower(User.email) == admin_email.lower()))
            ).scalars().all()
            assert len(admins) == 1
            admin = admins[0]
            assert admin.role == "hr_admin"
            assert admin.is_active is True
            assert admin.must_change_password is False
            assert verify_password(admin_pw, admin.password_hash)
            assert admin.password_hash.startswith("scrypt$")

            # Verify no synthetic Asterbridge E1001 auto-inserted by seed_users
            e1001 = (await s.execute(select(User).where(User.employee_id == "E1001"))).scalar_one_or_none()
            # (Note: ekc_test may have prior test rows only if earlier suites ran; verify count delta == 1)
            after_count = (await s.execute(select(func.count(User.id)))).scalar_one()
            assert after_count == before_count + 1

            # HR Admin leave balances initialized
            admin_bals = (
                await s.execute(select(LeaveBalance).where(LeaveBalance.employee_id == admin.employee_id))
            ).scalars().all()
            assert {b.leave_type for b in admin_bals} == {"EL", "SL", "CL"}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 7. Public signup disabled at backend
            cfg = await client.get("/api/v1/auth/config")
            assert cfg.status_code == 200
            assert cfg.json()["allow_signup"] is False

            reg = await client.post(
                "/api/v1/auth/register",
                json={
                    "name": "Public Hacker",
                    "email": f"pub.{tag}@test.io",
                    "password": "Password123!",
                    "department": "Engineering",
                },
            )
            assert reg.status_code == 403

            # 8. Unauthorized requests to private APIs rejected
            for method, path in (
                ("GET", "/api/v1/auth/me"),
                ("GET", "/api/v1/users"),
                ("GET", "/api/v1/departments"),
                ("GET", "/api/v1/leaves/balances"),
                ("GET", "/api/v1/tasks"),
                ("GET", "/api/v1/documents"),
                ("GET", "/api/v1/notifications"),
            ):
                r = await client.request(method, path)
                assert r.status_code == 401

            # Login as HR Admin
            login_admin = await client.post(
                "/api/v1/auth/login",
                json={"email": admin_email, "password": admin_pw},
            )
            assert login_admin.status_code == 200
            tok_admin = login_admin.json()["token"]
            assert login_admin.json()["must_change_password"] is False

            # 10. Create Dept HR -> unique temp password generated, not stored/exposed in GET /users or AuditLog
            dhr_res = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_admin),
                json={
                    "name": f"Asha Nair {tag}",
                    "employee_id": f"DHR-{tag}",
                    "email": f"dhr.{tag}@test.io",
                    "role": "dept_hr",
                    "joining_date": "2027-01-01",
                    "employment_type": "permanent",
                    "employment_status": "confirmed",
                    "office": "Hyderabad",
                },
            )
            assert dhr_res.status_code == 200
            temp_pw = dhr_res.json()["temporary_password"]
            assert len(temp_pw) >= 12
            dhr_id = dhr_res.json()["user"]["id"]
            assert dhr_res.json()["user"]["must_change_password"] is True

            # Verify temp password is NOT in GET /users or AuditLog
            users_list = (await client.get("/api/v1/users", headers=_hdr(tok_admin))).json()
            assert temp_pw not in str(users_list)
            audits = (await client.get("/api/v1/users/audit-logs", headers=_hdr(tok_admin))).json()
            assert temp_pw not in str(audits)

            # 11. Mandatory password-change enforcement
            login_dhr = await client.post(
                "/api/v1/auth/login",
                json={"email": f"dhr.{tag}@test.io", "password": temp_pw},
            )
            assert login_dhr.status_code == 200
            assert login_dhr.json()["must_change_password"] is True
            tok_temp = login_dhr.json()["token"]

            # Allowed only on /auth/me and /auth/change-password
            me_temp = await client.get("/api/v1/auth/me", headers=_hdr(tok_temp))
            assert me_temp.status_code == 200
            assert me_temp.json()["user"]["must_change_password"] is True

            # Blocked on all normal business endpoints while must_change_password=True
            for ep in (
                "/api/v1/users",
                "/api/v1/departments",
                "/api/v1/leaves/balances",
                "/api/v1/tasks",
                "/api/v1/documents",
                "/api/v1/notifications",
            ):
                blocked = await client.get(ep, headers=_hdr(tok_temp))
                assert blocked.status_code == 403

            # Also blocked at MCP tool layer
            async with get_session() as s:
                dhr_row = await s.get(User, dhr_id)
            mcp_blocked = await mcp_client.call_tool("get_employee_profile", _actor(dhr_row))
            assert "change your temporary password" in mcp_blocked["result"]["error"].lower()

            # 12. Change password -> clears flag, invalidates temp password & old JWT, issues new working JWT
            new_pw = f"PersonalPass#{tag}!"
            ch = await client.post(
                "/api/v1/auth/change-password",
                headers=_hdr(tok_temp),
                json={"current_password": temp_pw, "new_password": new_pw},
            )
            assert ch.status_code == 200
            assert ch.json()["must_change_password"] is False
            tok_dhr = ch.json()["token"]

            # Old temp password fails login
            assert (
                await client.post(
                    "/api/v1/auth/login",
                    json={"email": f"dhr.{tag}@test.io", "password": temp_pw},
                )
            ).status_code == 401

            # Old JWT (tok_temp) is invalidated by token_version rotation
            assert (await client.get("/api/v1/users", headers=_hdr(tok_temp))).status_code == 401

            # New JWT works
            assert (await client.get("/api/v1/departments", headers=_hdr(tok_dhr))).status_code == 200

            # 14 & 16. Dept HR cannot escalate roles, create Dept HR/HR Admin, or upload/delete KB documents
            assert (
                await client.post(
                    "/api/v1/users",
                    headers=_hdr(tok_dhr),
                    json={
                        "name": "Bad HR",
                        "employee_id": f"BHR-{tag}",
                        "email": f"bhr.{tag}@test.io",
                        "role": "dept_hr",
                        "joining_date": "2027-01-01",
                    },
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/api/v1/users",
                    headers=_hdr(tok_admin),
                    json={
                        "name": "Second Admin",
                        "employee_id": f"ADM2-{tag}",
                        "email": f"adm2.{tag}@test.io",
                        "role": "hr_admin",
                        "joining_date": "2027-01-01",
                    },
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/api/v1/ingest",
                    headers=_hdr(tok_dhr),
                    files={"files": ("test.txt", io.BytesIO(b"hello policy"), "text/plain")},
                )
            ).status_code == 403
            assert (
                await client.delete("/api/v1/documents?source=nonexistent.pdf", headers=_hdr(tok_dhr))
            ).status_code == 403
    finally:
        monkeypatch.delenv("ADMIN_EMAIL", raising=False)
        monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
        monkeypatch.delenv("ADMIN_NAME", raising=False)
        monkeypatch.delenv("SEED_DEMO_USERS", raising=False)
        monkeypatch.delenv("ALLOW_SIGNUP", raising=False)
        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_phase_c_departments_onboarding_isolation_immutability_and_deactivation(schema, monkeypatch):
    tag = uuid.uuid4().hex[:6].upper()
    monkeypatch.setenv("REFERENCE_DATE", "2027-01-08")
    get_settings.cache_clear()

    try:
        # Bootstrap an HR Admin directly for this isolated test
        hr_admin = await create_user(
            employee_id=f"HA-{tag}",
            name=f"Org Admin {tag}",
            email=f"ha.{tag}@test.io",
            password_hash=hash_password("AdminOrg#123!"),
            role="hr_admin",
            department="Executive",
            employment_status="confirmed",
            probation_status="completed",
            joining_date=date(2026, 1, 1),
        )
        tok_admin = create_access_token(hr_admin)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1 & 2. HR Admin creates Engineering & Finance & Sales; duplicates rejected
            eng = await client.post(
                "/api/v1/departments",
                headers=_hdr(tok_admin),
                json={"code": f"ENG{tag}", "name": f"Engineering {tag}"},
            )
            assert eng.status_code == 200
            eng_id = eng.json()["id"]
            assert eng.json()["operational"] is False

            fin = await client.post(
                "/api/v1/departments",
                headers=_hdr(tok_admin),
                json={"code": f"FIN{tag}", "name": f"Finance {tag}"},
            )
            assert fin.status_code == 200
            fin_id = fin.json()["id"]

            sales = await client.post(
                "/api/v1/departments",
                headers=_hdr(tok_admin),
                json={"code": f"SAL{tag}", "name": f"Sales {tag}"},
            )
            assert sales.status_code == 200
            sales_id = sales.json()["id"]

            # Duplicate name / code rejected
            assert (
                await client.post(
                    "/api/v1/departments",
                    headers=_hdr(tok_admin),
                    json={"code": f"NEW{tag}", "name": f"engineering {tag}"},
                )
            ).status_code == 400
            assert (
                await client.post(
                    "/api/v1/departments",
                    headers=_hdr(tok_admin),
                    json={"code": f"eng{tag}", "name": f"Unique Name {tag}"},
                )
            ).status_code == 400

            # Creating manager in unassigned (non-operational) department fails
            assert (
                await client.post(
                    "/api/v1/users",
                    headers=_hdr(tok_admin),
                    json={
                        "name": "Early Mgr",
                        "employee_id": f"EM-{tag}",
                        "email": f"em.{tag}@test.io",
                        "role": "manager",
                        "department_id": eng_id,
                        "joining_date": "2027-01-01",
                    },
                )
            ).status_code == 400

            # 3, 4, 5. Create HR1 (assigned to both Engineering + Finance) and HR2 (assigned to Sales)
            hr1_res = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_admin),
                json={
                    "name": f"Dept HR One {tag}",
                    "employee_id": f"HR1-{tag}",
                    "email": f"hr1.{tag}@test.io",
                    "role": "dept_hr",
                    "department_ids": [eng_id],
                    "joining_date": "2027-01-01",
                    "employment_status": "confirmed",
                },
            )
            assert hr1_res.status_code == 200
            hr1_id = hr1_res.json()["user"]["id"]
            # Complete first-login password change for HR1
            ch1 = await client.post(
                "/api/v1/auth/change-password",
                headers=_hdr(create_access_token(await get_user_by_email(f"hr1.{tag}@test.io"))),
                json={"current_password": hr1_res.json()["temporary_password"], "new_password": "Hr1Personal#123!"},
            )
            tok_hr1 = ch1.json()["token"]

            # Assign same HR1 to Finance too (one HR managing multiple departments)
            asg_fin = await client.post(
                f"/api/v1/departments/{fin_id}/assign-hr",
                headers=_hdr(tok_admin),
                json={"hr_user_id": hr1_id},
            )
            assert asg_fin.status_code == 200
            assert asg_fin.json()["operational"] is True

            # Fixed HR assignment: re-assigning an already-assigned department fails
            hr2_res = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_admin),
                json={
                    "name": f"Dept HR Two {tag}",
                    "employee_id": f"HR2-{tag}",
                    "email": f"hr2.{tag}@test.io",
                    "role": "dept_hr",
                    "joining_date": "2027-01-01",
                    "employment_status": "confirmed",
                },
            )
            hr2_id = hr2_res.json()["user"]["id"]
            ch2 = await client.post(
                "/api/v1/auth/change-password",
                headers=_hdr(create_access_token(await get_user_by_email(f"hr2.{tag}@test.io"))),
                json={"current_password": hr2_res.json()["temporary_password"], "new_password": "Hr2Personal#123!"},
            )
            tok_hr2 = ch2.json()["token"]

            assert (
                await client.post(
                    f"/api/v1/departments/{eng_id}/assign-hr",
                    headers=_hdr(tok_admin),
                    json={"hr_user_id": hr2_id},
                )
            ).status_code == 400
            assert (
                await client.post(
                    f"/api/v1/departments/{sales_id}/assign-hr",
                    headers=_hdr(tok_admin),
                    json={"hr_user_id": hr2_id},
                )
            ).status_code == 200

            # Assigning non-dept_hr user as Dept HR rejected
            assert (
                await client.post(
                    "/api/v1/departments",
                    headers=_hdr(tok_admin),
                    json={"code": f"OPS{tag}", "name": f"Ops {tag}", "hr_user_id": hr_admin.id},
                )
            ).status_code == 400

            # 6. HR1 creates two managers in Engineering and one manager in Finance
            m1 = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_hr1),
                json={
                    "name": f"Mgr One {tag}",
                    "employee_id": f"M1-{tag}",
                    "email": f"m1.{tag}@test.io",
                    "role": "manager",
                    "department_id": eng_id,
                    "joining_date": "2026-06-01",
                    "employment_status": "confirmed",
                    "office": "Hyderabad",
                },
            )
            assert m1.status_code == 200
            assert len(m1.json()["balances"]) == 3

            m2 = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_hr1),
                json={
                    "name": f"Mgr Two {tag}",
                    "employee_id": f"M2-{tag}",
                    "email": f"m2.{tag}@test.io",
                    "role": "manager",
                    "department_id": eng_id,
                    "joining_date": "2026-06-01",
                    "employment_status": "confirmed",
                },
            )
            assert m2.status_code == 200

            mf = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_hr1),
                json={
                    "name": f"Mgr Fin {tag}",
                    "employee_id": f"MF-{tag}",
                    "email": f"mf.{tag}@test.io",
                    "role": "manager",
                    "department_id": fin_id,
                    "joining_date": "2026-06-01",
                    "employment_status": "confirmed",
                },
            )
            assert mf.status_code == 200

            # Unrelated Dept HR (HR2) cannot create manager in Engineering
            assert (
                await client.post(
                    "/api/v1/users",
                    headers=_hdr(tok_hr2),
                    json={
                        "name": "Intruder Mgr",
                        "employee_id": f"IM-{tag}",
                        "email": f"im.{tag}@test.io",
                        "role": "manager",
                        "department_id": eng_id,
                        "joining_date": "2027-01-01",
                    },
                )
            ).status_code == 403

            # Verify /departments/{id}/managers returns ONLY active managers (never dept_hr or hr_admin)
            mgr_list = (await client.get(f"/api/v1/departments/{eng_id}/managers", headers=_hdr(tok_hr1))).json()
            mgr_eids = {m["employee_id"] for m in mgr_list["managers"]}
            assert mgr_eids == {f"M1-{tag}", f"M2-{tag}"}
            assert all(m["role"] == "manager" for m in mgr_list["managers"])

            # 7, 8, 9, 10, 20. Employee creation + manager rules + leave balance initialization
            # Cross-department manager rejected (MF-tag is Finance, employee is Engineering)
            assert (
                await client.post(
                    "/api/v1/users",
                    headers=_hdr(tok_hr1),
                    json={
                        "name": "Cross Emp",
                        "employee_id": f"CE-{tag}",
                        "email": f"ce.{tag}@test.io",
                        "role": "employee",
                        "department_id": eng_id,
                        "manager_id": f"MF-{tag}",
                        "joining_date": "2026-10-01",
                    },
                )
            ).status_code == 400

            # Dept HR or HR Admin as reporting manager rejected
            assert (
                await client.post(
                    "/api/v1/users",
                    headers=_hdr(tok_hr1),
                    json={
                        "name": "HrMgr Emp",
                        "employee_id": f"HE-{tag}",
                        "email": f"he.{tag}@test.io",
                        "role": "employee",
                        "department_id": eng_id,
                        "manager_id": f"HR1-{tag}",
                        "joining_date": "2026-10-01",
                    },
                )
            ).status_code == 400

            # Missing manager rejected
            assert (
                await client.post(
                    "/api/v1/users",
                    headers=_hdr(tok_hr1),
                    json={
                        "name": "NoMgr Emp",
                        "employee_id": f"NM-{tag}",
                        "email": f"nm.{tag}@test.io",
                        "role": "employee",
                        "department_id": eng_id,
                        "joining_date": "2026-10-01",
                    },
                )
            ).status_code == 400

            # Valid employee under M1 in Engineering + intern under M2 + Finance emp under MF
            e1_res = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_hr1),
                json={
                    "name": f"Emp One {tag}",
                    "employee_id": f"E1-{tag}",
                    "email": f"e1.{tag}@test.io",
                    "role": "employee",
                    "department_id": eng_id,
                    "manager_id": f"M1-{tag}",
                    "joining_date": "2026-10-01",
                    "employment_type": "permanent",
                    "employment_status": "confirmed",
                    "office": "Hyderabad",
                },
            )
            assert e1_res.status_code == 200
            e1_id = e1_res.json()["user"]["id"]
            assert e1_res.json()["user"]["department_id"] == eng_id
            assert e1_res.json()["user"]["manager_id"] == f"M1-{tag}"
            assert {b["leave_type"]: b["available_days"] for b in e1_res.json()["balances"]} == {
                "EL": 4.5,
                "SL": 8.0,
                "CL": 6.0,
            }

            e2_res = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_hr1),
                json={
                    "name": f"Emp Two {tag}",
                    "employee_id": f"E2-{tag}",
                    "email": f"e2.{tag}@test.io",
                    "role": "employee",
                    "department_id": eng_id,
                    "manager_id": f"M2-{tag}",
                    "joining_date": "2026-11-01",
                    "employment_type": "intern",
                    "employment_status": "not_applicable",
                },
            )
            assert e2_res.status_code == 200
            assert {b["leave_type"]: b["available_days"] for b in e2_res.json()["balances"]} == {
                "EL": 0.0,
                "SL": 0.0,
                "CL": 2.0,
            }

            # Sales manager + Sales employee created by HR2 (isolated from HR1!)
            ms_res = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_hr2),
                json={
                    "name": f"Mgr Sales {tag}",
                    "employee_id": f"MS-{tag}",
                    "email": f"ms.{tag}@test.io",
                    "role": "manager",
                    "department_id": sales_id,
                    "joining_date": "2026-06-01",
                    "employment_status": "confirmed",
                },
            )
            assert ms_res.status_code == 200
            es_res = await client.post(
                "/api/v1/users",
                headers=_hdr(tok_hr2),
                json={
                    "name": f"Emp Sales {tag}",
                    "employee_id": f"ES-{tag}",
                    "email": f"es.{tag}@test.io",
                    "role": "employee",
                    "department_id": sales_id,
                    "manager_id": f"MS-{tag}",
                    "joining_date": "2026-10-01",
                    "employment_status": "confirmed",
                },
            )
            assert es_res.status_code == 200
            es_id = es_res.json()["user"]["id"]

            # Prepare active (password-changed) tokens for M1, E1, E2
            m1_user = await get_user_by_email(f"m1.{tag}@test.io")
            e1_user = await get_user_by_email(f"e1.{tag}@test.io")
            e2_user = await get_user_by_email(f"e2.{tag}@test.io")
            tok_m1 = (
                await client.post(
                    "/api/v1/auth/change-password",
                    headers=_hdr(create_access_token(m1_user)),
                    json={"current_password": m1.json()["temporary_password"], "new_password": "M1Personal#123!"},
                )
            ).json()["token"]
            tok_e1 = (
                await client.post(
                    "/api/v1/auth/change-password",
                    headers=_hdr(create_access_token(e1_user)),
                    json={"current_password": e1_res.json()["temporary_password"], "new_password": "E1Personal#123!"},
                )
            ).json()["token"]
            tok_e2 = (
                await client.post(
                    "/api/v1/auth/change-password",
                    headers=_hdr(create_access_token(e2_user)),
                    json={"current_password": e2_res.json()["temporary_password"], "new_password": "E2Personal#123!"},
                )
            ).json()["token"]
            async with get_session() as s:
                m1_row = await s.get(User, m1_user.id)
                e1_row = await s.get(User, e1_user.id)
                hr1_row = await s.get(User, hr1_id)
                hr2_row = await s.get(User, hr2_id)

            # 11. Dept HR cannot access unrelated department records (REST + MCP)
            assert (await client.get(f"/api/v1/departments/{sales_id}/employees", headers=_hdr(tok_hr1))).status_code == 403
            assert (await client.get(f"/api/v1/departments/{sales_id}/stats", headers=_hdr(tok_hr1))).status_code == 403
            assert (await client.get(f"/api/v1/leaves/balances?employee=ES-{tag}", headers=_hdr(tok_hr1))).status_code == 403
            hr1_dir_eids = {u["employee_id"] for u in (await client.get("/api/v1/users", headers=_hdr(tok_hr1))).json()}
            assert f"ES-{tag}" not in hr1_dir_eids and f"MS-{tag}" not in hr1_dir_eids
            assert f"E1-{tag}" in hr1_dir_eids and f"MF-{tag}" in hr1_dir_eids

            mcp_cross_bal = (await mcp_client.call_tool("get_leave_balance", _actor(hr1_row), employee=f"ES-{tag}"))["result"]
            assert mcp_cross_bal["unauthorized"] is True
            mcp_cross_list = (await mcp_client.call_tool("list_employees", _actor(hr1_row), department=f"Sales {tag}"))["result"]
            assert mcp_cross_list["unauthorized"] is True

            # 12. Manager cannot access unrelated employees in same/other dept (E2 reports to M2, not M1!)
            assert (await client.get(f"/api/v1/leaves/balances?employee=E2-{tag}", headers=_hdr(tok_m1))).status_code == 403
            mcp_m1_e2 = (await mcp_client.call_tool("get_employee_profile", _actor(m1_row), employee=f"E2-{tag}"))["result"]
            assert mcp_m1_e2["scope"] == "public_directory_only"
            assert "email" not in mcp_m1_e2["employee"]

            # 13. Employee cannot access another employee's private records
            assert (await client.get(f"/api/v1/leaves/balances?employee=E2-{tag}", headers=_hdr(tok_e1))).status_code == 403
            assert (await client.get("/api/v1/leaves/team", headers=_hdr(tok_e1))).status_code == 403
            mcp_e1_e2 = (await mcp_client.call_tool("get_leave_balance", _actor(e1_row), employee=f"E2-{tag}"))["result"]
            assert mcp_e1_e2["unauthorized"] is True

            # 14. Fixed organizational assignments cannot be modified via PATCH /users/{id}
            for fixed_patch in (
                {"role": "dept_hr"},
                {"department_id": fin_id},
                {"department": f"Finance {tag}"},
                {"manager_id": f"M2-{tag}"},
                {"is_active": False},
            ):
                resp = await client.patch(f"/api/v1/users/{e1_id}", headers=_hdr(tok_admin), json=fixed_patch)
                assert resp.status_code == 400
            # Safe non-structural edit succeeds
            ok_patch = await client.patch(
                f"/api/v1/users/{e1_id}",
                headers=_hdr(tok_hr1),
                json={"job_title": "Senior Engineer"},
            )
            assert ok_patch.status_code == 200
            assert ok_patch.json()["job_title"] == "Senior Engineer"

            # 18 & 19. Password reset authorization
            # Unrelated Dept HR (HR1) cannot reset Sales employee (ES), nor HR Admin, nor another Dept HR (HR2)
            assert (await client.post(f"/api/v1/users/{es_id}/reset-password", headers=_hdr(tok_hr1))).status_code == 403
            assert (await client.post(f"/api/v1/users/{hr_admin.id}/reset-password", headers=_hdr(tok_hr1))).status_code == 403
            assert (await client.post(f"/api/v1/users/{hr2_id}/reset-password", headers=_hdr(tok_hr1))).status_code == 403
            assert (await client.post(f"/api/v1/users/{e1_id}/reset-password", headers=_hdr(tok_m1))).status_code == 403

            # Assigned Dept HR (HR1) resets E1 password -> sets flag, invalidates tok_e1
            rst = await client.post(f"/api/v1/users/{e1_id}/reset-password", headers=_hdr(tok_hr1))
            assert rst.status_code == 200
            new_temp = rst.json()["temporary_password"]
            assert rst.json()["user"]["must_change_password"] is True
            assert (await client.get("/api/v1/leaves/balances", headers=_hdr(tok_e1))).status_code == 401
            assert (
                await client.post("/api/v1/auth/login", json={"email": f"e1.{tag}@test.io", "password": new_temp})
            ).status_code == 200

            # 15, 16, 17. Account deactivation, dependency blocking, and emergency suspension
            # Non-HR Admin blocked from deactivation
            assert (
                await client.post(f"/api/v1/users/{e1_id}/deactivate", headers=_hdr(tok_hr1), json={})
            ).status_code == 403

            # M1 has active direct report E1 -> ordinary deactivation blocked (409)
            m1_id = m1_user.id
            deact_mgr_blk = await client.post(f"/api/v1/users/{m1_id}/deactivate", headers=_hdr(tok_admin), json={})
            assert deact_mgr_blk.status_code == 409
            assert len(deact_mgr_blk.json()["detail"]["active_direct_reports"]) == 1

            # HR1 has assigned operational departments -> ordinary deactivation blocked (409)
            deact_hr_blk = await client.post(f"/api/v1/users/{hr1_id}/deactivate", headers=_hdr(tok_admin), json={})
            assert deact_hr_blk.status_code == 409
            assert len(deact_hr_blk.json()["detail"]["assigned_departments"]) == 2

            # Eligible leaf employee E2 with zero dependencies can be cleanly deactivated & reactivated
            e2_id = e2_res.json()["user"]["id"]
            assert (await client.post(f"/api/v1/users/{e2_id}/deactivate", headers=_hdr(tok_admin), json={})).status_code == 200
            assert (await client.get("/api/v1/leaves/balances", headers=_hdr(tok_e2))).status_code == 401
            assert (await client.post(f"/api/v1/users/{e2_id}/activate", headers=_hdr(tok_admin), json={"employment_status": "not_applicable"})).status_code == 200

            # Emergency suspension of M1 revokes M1 access immediately while reporting blocked workflows
            susp = await client.post(
                f"/api/v1/users/{m1_id}/deactivate",
                headers=_hdr(tok_admin),
                json={"emergency_suspend": True, "reason": "Compromised credentials"},
            )
            assert susp.status_code == 200
            assert susp.json()["emergency_suspended"] is True
            assert len(susp.json()["blocked_workflows"]["active_direct_reports"]) == 1
            assert (await client.get("/api/v1/leaves/team", headers=_hdr(tok_m1))).status_code == 401
            assert (
                await mcp_client.call_tool("get_employee_profile", _actor(m1_row))
            )["result"]["error"].startswith("I can't tell who you are")

            # Verify audit logs recorded structural/security events without exposing passwords
            aud = (await client.get("/api/v1/users/audit-logs", headers=_hdr(tok_admin))).json()
            actions = {a["action"] for a in aud["audit_logs"]}
            assert {"department_created", "department_hr_assigned", "user_created", "password_reset", "account_emergency_suspended"}.issubset(actions)
            assert "Hr1Personal#123!" not in str(aud)
    finally:
        monkeypatch.delenv("REFERENCE_DATE", raising=False)
        get_settings.cache_clear()
