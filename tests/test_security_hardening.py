"""Tests for minimal HR security hardening:
1. Initial HR Admin protection via ADMIN_EMAIL + startup reactivation.
2. Initial HR vs regular HR privilege boundaries.
3. Transaction-safe last-active-HR protection (including concurrency).
4. Lightweight audit_logs table (without storing passwords).
5. Synchronization between employment_status='inactive' and is_active=False.
"""
import asyncio
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from tests.conftest import needs_db


@needs_db
async def test_initial_hr_admin_privileges_and_protections(people, monkeypatch):
    from app.config import get_settings
    from app.main import app
    from app.security import create_access_token, hash_password
    from db.bootstrap import seed_users
    from db.models import AuditLog, User
    from db.session import get_session
    from db.user_repository import create_user, get_user_by_email, update_user

    tag = uuid.uuid4().hex[:6]
    init_email = f"init.hr.{tag}@test.io"
    monkeypatch.setenv("ADMIN_EMAIL", init_email)
    monkeypatch.setenv("ADMIN_PASSWORD", "InitAdmin123!")
    monkeypatch.setenv("ADMIN_NAME", f"Initial HR {tag}")
    monkeypatch.setenv("SEED_DEMO_USERS", "false")
    get_settings.cache_clear()

    try:
        # 1. Startup seeding creates the initial HR Admin active & confirmed
        await seed_users()
        init_hr = await get_user_by_email(init_email)
        assert init_hr is not None
        assert init_hr.role == "hr"
        assert init_hr.is_active is True
        assert init_hr.employment_status == "confirmed"

        # 2. Simulate accidental DB deactivation/demotion; next seed_users restores active HR
        async with get_session() as s:
            u = await s.get(User, init_hr.id)
            u.is_active = False
            u.employment_status = "inactive"
            u.role = "employee"
        await seed_users()
        init_hr = await get_user_by_email(init_email)
        assert init_hr.role == "hr"
        assert init_hr.is_active is True
        assert init_hr.employment_status == "confirmed"

        # Create a regular HR account cleanly
        reg_hr = await create_user(
            name=f"Reg HR {tag}",
            email=f"reg.hr.{tag}@test.io",
            password_hash=hash_password("RegHrPass123!"),
            role="hr",
            department="People Operations",
            employment_status="confirmed",
            probation_status="completed",
        )

        tok_init = create_access_token(init_hr)
        tok_reg = create_access_token(reg_hr)
        tok_emp = create_access_token(people.eng1)
        hdr_init = {"Authorization": f"Bearer {tok_init}"}
        hdr_reg = {"Authorization": f"Bearer {tok_reg}"}
        hdr_emp = {"Authorization": f"Bearer {tok_emp}"}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Verify /auth/me exposes is_initial_hr_admin accurately
            me_init = (await client.get("/api/v1/auth/me", headers=hdr_init)).json()["user"]
            me_reg = (await client.get("/api/v1/auth/me", headers=hdr_reg)).json()["user"]
            assert me_init["is_initial_hr_admin"] is True
            assert me_reg["is_initial_hr_admin"] is False

            # Regular HR cannot demote or deactivate initial HR Admin
            r_demote = await client.patch(
                f"/api/v1/users/{init_hr.id}",
                headers=hdr_reg,
                json={"role": "employee"},
            )
            assert r_demote.status_code == 403
            r_deact = await client.patch(
                f"/api/v1/users/{init_hr.id}",
                headers=hdr_reg,
                json={"is_active": False},
            )
            assert r_deact.status_code == 403
            r_inact = await client.patch(
                f"/api/v1/users/{init_hr.id}",
                headers=hdr_reg,
                json={"employment_status": "inactive"},
            )
            assert r_inact.status_code == 403

            # Regular HR cannot create a new HR account or promote an employee to HR
            r_create_hr = await client.post(
                "/api/v1/users",
                headers=hdr_reg,
                json={
                    "name": f"Blocked HR {tag}",
                    "email": f"blocked.hr.{tag}@test.io",
                    "password": "Password123!",
                    "role": "hr",
                },
            )
            assert r_create_hr.status_code == 403

            r_prom_hr = await client.patch(
                f"/api/v1/users/{people.eng1.id}",
                headers=hdr_reg,
                json={"role": "hr"},
            )
            assert r_prom_hr.status_code == 403

            # Regular HR cannot modify another HR account's role or activation status
            r_demote_other = await client.patch(
                f"/api/v1/users/{people.hr.id}",
                headers=hdr_reg,
                json={"role": "manager"},
            )
            assert r_demote_other.status_code == 403
            r_deact_other = await client.patch(
                f"/api/v1/users/{people.hr.id}",
                headers=hdr_reg,
                json={"is_active": False},
            )
            assert r_deact_other.status_code == 403

            # Regular HR retains company-wide management: create employee/manager, assign manager, onboard
            r_create_emp = await client.post(
                "/api/v1/users",
                headers=hdr_reg,
                json={
                    "name": f"New Emp {tag}",
                    "email": f"new.emp.{tag}@test.io",
                    "password": "EmpSecretPassword123!",
                    "role": "employee",
                    "department": "Engineering",
                },
            )
            assert r_create_emp.status_code == 200
            new_emp_id = r_create_emp.json()["id"]

            r_onboard = await client.post(
                f"/api/v1/users/{new_emp_id}/onboard",
                headers=hdr_reg,
                json={
                    "joining_date": "2027-01-08",
                    "employment_type": "permanent",
                    "employment_status": "confirmed",
                    "manager_id": people.mgr.employee_id,
                    "department": "Engineering",
                    "office": "Hyderabad",
                    "leave_year": 2027,
                },
            )
            assert r_onboard.status_code == 200
            assert r_onboard.json()["manager_id"] == people.mgr.employee_id

            # Regular HR can promote an employee to manager and reassign manager
            r_prom_mgr = await client.patch(
                f"/api/v1/users/{people.eng1.id}",
                headers=hdr_reg,
                json={"role": "manager", "manager_id": people.mgr.employee_id},
            )
            assert r_prom_mgr.status_code == 200
            assert r_prom_mgr.json()["role"] == "manager"

            # Initial HR Admin CAN create an HR account, promote to HR, and demote non-initial HR
            r_init_create_hr = await client.post(
                "/api/v1/users",
                headers=hdr_init,
                json={
                    "name": f"Created HR {tag}",
                    "email": f"created.hr.{tag}@test.io",
                    "password": "HrSecretPassword123!",
                    "role": "hr",
                },
            )
            assert r_init_create_hr.status_code == 200
            created_hr_id = r_init_create_hr.json()["id"]

            r_init_promote = await client.patch(
                f"/api/v1/users/{people.eng2.id}",
                headers=hdr_init,
                json={"role": "hr"},
            )
            assert r_init_promote.status_code == 200
            assert r_init_promote.json()["role"] == "hr"

            r_init_demote = await client.patch(
                f"/api/v1/users/{created_hr_id}",
                headers=hdr_init,
                json={"role": "employee"},
            )
            assert r_init_demote.status_code == 200
            assert r_init_demote.json()["role"] == "employee"

            # Employee still blocked with 403
            assert (
                await client.patch(
                    f"/api/v1/users/{people.eng2.id}",
                    headers=hdr_emp,
                    json={"role": "manager"},
                )
            ).status_code == 403

            # Verify employment_status="inactive" synchronizes is_active=False and blocks auth
            r_make_inactive = await client.patch(
                f"/api/v1/users/{new_emp_id}",
                headers=hdr_reg,
                json={"employment_status": "inactive"},
            )
            assert r_make_inactive.status_code == 200
            assert r_make_inactive.json()["is_active"] is False

            r_login_inact = await client.post(
                "/api/v1/auth/login",
                json={"email": f"new.emp.{tag}@test.io", "password": "EmpSecretPassword123!"},
            )
            assert r_login_inact.status_code == 401

            # Verify AuditLog entries recorded with actor, target, action, diffs, and NO passwords
            async with get_session() as s:
                logs = (
                    await s.execute(
                        select(AuditLog).where(
                            AuditLog.target_user_id.in_(
                                [new_emp_id, people.eng1.id, created_hr_id, people.eng2.id]
                            )
                        )
                    )
                ).scalars().all()
            assert len(logs) >= 5
            actions = {lg.action for lg in logs}
            assert {"user_created", "user_onboarded", "user_updated"} <= actions
            for lg in logs:
                assert lg.created_at is not None
                assert lg.actor_user_id in (reg_hr.id, init_hr.id)
                serialized = str(lg.changes).lower()
                assert "password" not in serialized
                assert "empsecret" not in serialized
                assert "hrsecret" not in serialized

            # Test direct repository protection: initial HR cannot be deactivated even via update_user
            with pytest.raises(ValueError, match="initial HR Admin"):
                await update_user(init_hr.id, is_active=False)
    finally:
        monkeypatch.delenv("ADMIN_EMAIL", raising=False)
        monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
        monkeypatch.delenv("ADMIN_NAME", raising=False)
        monkeypatch.delenv("SEED_DEMO_USERS", raising=False)
        get_settings.cache_clear()


@needs_db
async def test_last_active_hr_protection_concurrent_and_inactive_sync(monkeypatch):
    from app.config import get_settings
    from app.security import hash_password
    from db.models import User
    from db.session import get_session
    from db.user_repository import create_user, update_user

    tag = uuid.uuid4().hex[:6]
    monkeypatch.setenv("ADMIN_EMAIL", "")
    get_settings.cache_clear()
    try:
        # Snapshot & temporarily deactivate any pre-existing test HRs from earlier tests in ekc_test,
        # OR test cleanly by keeping only 2 active HRs and running concurrent deactivation!
        async with get_session() as s:
            prev_hrs = (
                await s.execute(select(User.id).where(User.role == "hr", User.is_active.is_(True)))
            ).scalars().all()
            for uid in prev_hrs:
                u = await s.get(User, uid)
                u.is_active = False

        try:
            hr1 = await create_user(
                name=f"LastHR1 {tag}",
                email=f"lasthr1.{tag}@test.io",
                password_hash=hash_password("Pass1234!"),
                role="hr",
                employment_status="confirmed",
            )
            hr2 = await create_user(
                name=f"LastHR2 {tag}",
                email=f"lasthr2.{tag}@test.io",
                password_hash=hash_password("Pass1234!"),
                role="hr",
                employment_status="confirmed",
            )

            # Concurrently try to deactivate BOTH HR accounts: at most one can succeed!
            res1, res2 = await asyncio.gather(
                update_user(hr1.id, is_active=False),
                update_user(hr2.id, employment_status="inactive"),
                return_exceptions=True,
            )
            failures = [r for r in (res1, res2) if isinstance(r, Exception)]
            successes = [r for r in (res1, res2) if not isinstance(r, Exception)]
            assert len(successes) == 1
            assert len(failures) == 1
            assert "last active HR" in str(failures[0])

            # The remaining active HR cannot be demoted either
            survivor = hr2 if isinstance(res1, User) else hr1
            with pytest.raises(ValueError, match="last active HR"):
                await update_user(survivor.id, role="employee")
        finally:
            async with get_session() as s:
                for uid in prev_hrs:
                    u = await s.get(User, uid)
                    if u:
                        u.is_active = True
    finally:
        monkeypatch.delenv("ADMIN_EMAIL", raising=False)
        get_settings.cache_clear()
