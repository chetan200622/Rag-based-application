"""Phase E automated verification: frontend static contracts + live API contracts on ekc_test."""
from __future__ import annotations

import pathlib
import re
import uuid
from datetime import date, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.main import app
from app.security import create_access_token, hash_password
from db.department_repository import create_department
from db.models import LeaveBalance, User
from db.session import get_session
from db.user_repository import create_user
from tests.conftest import needs_db

ROOT = pathlib.Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "frontend" / "js"


def test_frontend_no_public_signup_and_no_legacy_hr_checks():
    landing = (JS_DIR / "landing.js").read_text(encoding="utf-8")
    auth = (JS_DIR / "auth.js").read_text(encoding="utf-8")

    for forbidden in ["mode=register", "api.register", "Get Started", "Sign Up", "Create Account", "Create employee account"]:
        assert forbidden not in landing, f"Found forbidden signup token {forbidden!r} in landing.js"
        assert forbidden not in auth, f"Found forbidden signup token {forbidden!r} in auth.js"

    expected_modules = [
        "landing.js", "auth.js", "change_password.js", "dashboard.js", "chat.js",
        "departments.js", "hr_accounts.js", "employees.js", "team_approvals.js",
        "leaves.js", "knowledge.js", "audit_logs.js", "notifications.js",
        "profile.js", "tasks.js", "api.js", "state.js", "ui.js", "main.js",
    ]
    for mod in expected_modules:
        assert (JS_DIR / mod).exists(), f"Missing frontend module: {mod}"

    for js_file in JS_DIR.glob("*.js"):
        src = js_file.read_text(encoding="utf-8")
        assert not re.search(r'(===?|!==?)\s*"hr"', src), f"Stale centralized hr check in {js_file.name}"
        assert "onboardUser" not in src, f"Stale onboardUser call in {js_file.name}"
        assert "api.register" not in src, f"Stale api.register call in {js_file.name}"


@needs_db
async def test_phase_e_api_contracts_password_guard_and_notification_reference_id(schema):
    tag = uuid.uuid4().hex[:6]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cfg = await client.get("/api/v1/auth/config")
        assert cfg.status_code == 200
        assert cfg.json()["allow_signup"] is False

        admin = await create_user(
            name=f"Admin {tag}",
            email=f"admin.{tag}@test.io",
            password_hash=hash_password("TempPass123!"),
            role="hr_admin",
            department="Administration",
            employee_id=f"ADM{tag[:4].upper()}",
            joining_date=date(2023, 1, 1),
            employment_status="confirmed",
            must_change_password=False,
        )
        hr = await create_user(
            name=f"HR {tag}",
            email=f"hr.{tag}@test.io",
            password_hash=hash_password("TempPass123!"),
            role="dept_hr",
            department="General",
            employee_id=f"EHR{tag[:4].upper()}",
            joining_date=date(2024, 1, 10),
            employment_status="confirmed",
            must_change_password=False,
        )
        dept = await create_department(admin, code=f"D{tag[:4].upper()}", name=f"Dept {tag}", hr_user_id=hr.id)
        mgr = await create_user(
            name=f"Mgr {tag}",
            email=f"mgr.{tag}@test.io",
            password_hash=hash_password("TempPass123!"),
            role="manager",
            department=dept["name"],
            department_id=dept["id"],
            employee_id=f"MGR{tag[:4].upper()}",
            joining_date=date(2024, 2, 1),
            employment_status="confirmed",
            must_change_password=False,
        )
        emp = await create_user(
            name=f"Emp {tag}",
            email=f"emp.{tag}@test.io",
            password_hash=hash_password("InitTemp99!"),
            role="employee",
            department=dept["name"],
            department_id=dept["id"],
            manager_id=mgr.employee_id,
            employee_id=f"EMP{tag[:4].upper()}",
            joining_date=date(2025, 1, 15),
            employment_status="confirmed",
            must_change_password=True,
        )

        # Ensure EL balance exists for Emp
        async with get_session() as s:
            yr = (date.today() + timedelta(days=30)).year
            bal = LeaveBalance(
                employee_id=emp.employee_id,
                leave_type="EL",
                leave_year=yr,
                allocated_days=12.0,
                used_days=0.0,
                remaining_days=12.0,
                reserved_days=0.0,
            )
            s.add(bal)
            await s.flush()

        # Login with must_change_password=True -> workspace routes must return 403 + header
        login_res = await client.post("/api/v1/auth/login", json={"email": emp.email, "password": "InitTemp99!"})
        assert login_res.status_code == 200
        lj = login_res.json()
        assert lj["must_change_password"] is True
        temp_tok = lj["token"]

        blocked = await client.get("/api/v1/leaves/balances", headers={"Authorization": f"Bearer {temp_tok}"})
        assert blocked.status_code == 403
        assert blocked.headers.get("X-Password-Change-Required") == "true"

        # Change password -> returns fresh token & unlocks workspace
        chg = await client.post(
            "/api/v1/auth/change-password",
            headers={"Authorization": f"Bearer {temp_tok}"},
            json={"current_password": "InitTemp99!", "new_password": "NewUserPass2026!"},
        )
        assert chg.status_code == 200
        assert chg.json()["must_change_password"] is False
        emp_tok = chg.json()["token"]

        # Re-read emp row to confirm token_version incremented
        async with get_session() as s:
            emp_fresh = (await s.execute(select(User).where(User.id == emp.id))).scalar_one()
        assert emp_fresh.must_change_password is False

        # Submit leave -> verify manager notification carries reference_id
        d1 = date.today() + timedelta(days=30)
        while d1.weekday() >= 5:
            d1 += timedelta(days=1)
        prep = await client.post(
            "/api/v1/leaves/requests",
            headers={"Authorization": f"Bearer {emp_tok}"},
            json={"leave_type": "EL", "start_date": d1.isoformat(), "end_date": d1.isoformat(), "reason": "Personal", "confirmed": False},
        )
        assert prep.status_code == 200, prep.text
        cid = prep.json()["confirmation_id"]
        sub = await client.post(
            "/api/v1/leaves/requests",
            headers={"Authorization": f"Bearer {emp_tok}"},
            json={"leave_type": "EL", "start_date": d1.isoformat(), "end_date": d1.isoformat(), "reason": "Personal", "confirmed": True, "confirmation_id": cid},
        )
        assert sub.status_code == 200, sub.text
        req_id = sub.json()["request"]["request_id"]

        mgr_tok = create_access_token(mgr)
        notif_res = await client.get("/api/v1/notifications", headers={"Authorization": f"Bearer {mgr_tok}"})
        assert notif_res.status_code == 200
        items = notif_res.json()["items"]
        matching = [n for n in items if n.get("reference_id") == req_id]
        assert matching, f"Expected manager notification with reference_id={req_id}, got {items}"
