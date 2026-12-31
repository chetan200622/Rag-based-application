"""Tests for Google Identity Services login & first-login activation (mocked token verification).

Note: These tests mock `google.oauth2.id_token.verify_oauth2_token` and verify backend
logic, token validation, replay protection, RBAC, and recovery safeguards. They do not
replace manual live browser testing with a real Google account.
"""
import uuid
from datetime import date
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.main import app
from app.security import hash_password
from db.models import AuditLog, User
from db.session import get_session
from db.user_repository import create_user, reset_user_password
from tests.conftest import needs_db

FAKE_CLIENT_ID = "1234567890-testclient.apps.googleusercontent.com"


def _fake_verify(payload_by_token: dict):
    def _verify(token: str, _request, audience: str):
        if audience != FAKE_CLIENT_ID:
            raise ValueError("Wrong audience")
        val = payload_by_token.get(token)
        if val is None:
            raise ValueError("Invalid or expired token")
        if isinstance(val, Exception):
            raise val
        return val

    return _verify


@pytest.fixture
def google_cfg(monkeypatch):
    monkeypatch.setattr("app.config.settings.google_client_id", FAKE_CLIENT_ID)
    return FAKE_CLIENT_ID


async def test_public_config_exposes_only_public_google_client_id(google_cfg):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/v1/auth/config")
        assert r.status_code == 200
        body = r.json()
        assert body == {"allow_signup": False, "google_client_id": FAKE_CLIENT_ID}
        assert "secret" not in str(body).lower()
        assert "groq" not in str(body).lower()


@needs_db
async def test_google_activation_login_security_and_recovery(schema, google_cfg):
    tag = uuid.uuid4().hex[:6].upper()
    temp_pw = f"TempPass#{tag}!"
    emp_email = f"gemp.{tag.lower()}@test.io"
    emp2_email = f"gemp2.{tag.lower()}@test.io"
    sub1 = f"google-sub-1-{tag}"
    sub2 = f"google-sub-2-{tag}"

    admin = await create_user(
        name=f"GAdm {tag}", email=f"gadm.{tag.lower()}@test.io",
        password_hash=hash_password(f"Adm#{tag}!9"), role="hr_admin",
        department="Executive", employee_id=f"GA{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", must_change_password=False,
    )
    emp = await create_user(
        name=f"GEmp {tag}", email=emp_email,
        password_hash=hash_password(temp_pw), role="employee",
        department="Engineering", employee_id=f"GE{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", must_change_password=True,
    )
    emp2 = await create_user(
        name=f"GEmp2 {tag}", email=emp2_email,
        password_hash=hash_password(temp_pw), role="employee",
        department="Engineering", employee_id=f"GF{tag}",
        joining_date=date(2025, 1, 1), employment_status="confirmed",
        probation_status="completed", must_change_password=True,
    )

    tokens = {
        "tok-emp-valid": {"sub": sub1, "email": emp_email, "email_verified": True, "iss": "https://accounts.google.com", "role": "hr_admin"},
        "tok-wrong-email": {"sub": f"sub-other-{tag}", "email": f"wrong.{tag.lower()}@test.io", "email_verified": True, "iss": "https://accounts.google.com"},
        "tok-unverified": {"sub": sub1, "email": emp_email, "email_verified": False, "iss": "https://accounts.google.com"},
        "tok-bad-iss": {"sub": sub1, "email": emp_email, "email_verified": True, "iss": "https://evil.example"},
        "tok-unknown": {"sub": f"sub-unknown-{tag}", "email": f"nobody.{tag.lower()}@test.io", "email_verified": True, "iss": "https://accounts.google.com"},
        "tok-emp2-valid": {"sub": sub2, "email": emp2_email, "email_verified": True, "iss": "https://accounts.google.com"},
        "tok-dup-sub-for-emp2": {"sub": sub1, "email": emp2_email, "email_verified": True, "iss": "https://accounts.google.com"},
        "tok-expired": ValueError("Token expired"),
    }

    with patch("google.oauth2.id_token.verify_oauth2_token", side_effect=_fake_verify(tokens)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Public signup remains disabled
            assert (await client.post("/api/v1/auth/register", json={"name": "Nope", "email": "n@test.io", "password": "ValidPassword1!"})).status_code == 403

            # 2. Unknown Google account rejected (no auto-create)
            r_unk = await client.post("/api/v1/auth/google/login", json={"credential": "tok-unknown"})
            assert r_unk.status_code == 403

            # 3. Registered but unlinked account cannot bypass temp-password activation
            r_unlinked = await client.post("/api/v1/auth/google/login", json={"credential": "tok-emp-valid"})
            assert r_unlinked.status_code == 403
            assert "not linked" in r_unlinked.json()["detail"].lower()

            # 4. Wrong temp password cannot obtain activation token
            assert (await client.post("/api/v1/auth/login", json={"email": emp_email, "password": "WrongPassword!"})).status_code == 401

            # 5. Valid temp login issues restricted activation token (blocked from workspace!)
            r_tmp = await client.post("/api/v1/auth/login", json={"email": emp_email, "password": temp_pw})
            assert r_tmp.status_code == 200 and r_tmp.json()["must_change_password"] is True
            act_hdr = {"Authorization": f"Bearer {r_tmp.json()['token']}"}
            assert (await client.get("/api/v1/leaves/balances", headers=act_hdr)).status_code == 403

            # 6. Mismatched email, unverified email, bad issuer, expired/invalid tokens rejected
            assert (await client.post("/api/v1/auth/google/activate", headers=act_hdr, json={"credential": "tok-wrong-email"})).status_code == 403
            assert (await client.post("/api/v1/auth/google/activate", headers=act_hdr, json={"credential": "tok-unverified"})).status_code == 403
            assert (await client.post("/api/v1/auth/google/activate", headers=act_hdr, json={"credential": "tok-bad-iss"})).status_code == 401
            assert (await client.post("/api/v1/auth/google/activate", headers=act_hdr, json={"credential": "tok-expired"})).status_code == 401
            assert (await client.post("/api/v1/auth/google/activate", headers=act_hdr, json={"credential": "tok-not-real-jwt"})).status_code == 401

            # 7. Successful Google activation with matching verified email
            r_act = await client.post("/api/v1/auth/google/activate", headers=act_hdr, json={"credential": "tok-emp-valid"})
            assert r_act.status_code == 200, r_act.text
            assert r_act.json()["must_change_password"] is False
            # Google token's spoofed role="hr_admin" is ignored!
            assert r_act.json()["user"]["role"] == "employee"
            assert r_act.json()["user"]["google_linked"] is True
            ws_hdr = {"Authorization": f"Bearer {r_act.json()['token']}"}
            assert (await client.get("/api/v1/leaves/balances", headers=ws_hdr)).status_code == 200

            # 8. Old activation token is invalidated & replay fails
            assert (await client.post("/api/v1/auth/google/activate", headers=act_hdr, json={"credential": "tok-emp-valid"})).status_code == 401
            assert (await client.post("/api/v1/auth/google/activate", headers=ws_hdr, json={"credential": "tok-emp-valid"})).status_code == 400

            # 9. Temporary password is permanently invalidated
            assert (await client.post("/api/v1/auth/login", json={"email": emp_email, "password": temp_pw})).status_code == 401

            # 10. Subsequent direct Google login succeeds and preserves real role
            r_gl = await client.post("/api/v1/auth/google/login", json={"credential": "tok-emp-valid"})
            assert r_gl.status_code == 200
            assert r_gl.json()["user"]["role"] == "employee"
            assert r_gl.json()["must_change_password"] is False

            # 11. Duplicate google_sub cannot be linked to another employee
            r_tmp2 = await client.post("/api/v1/auth/login", json={"email": emp2_email, "password": temp_pw})
            act_hdr2 = {"Authorization": f"Bearer {r_tmp2.json()['token']}"}
            r_dup = await client.post("/api/v1/auth/google/activate", headers=act_hdr2, json={"credential": "tok-dup-sub-for-emp2"})
            assert r_dup.status_code == 409

            # 12. Password-based activation alternative still works on emp2
            r_pw_act = await client.post(
                "/api/v1/auth/change-password",
                headers=act_hdr2,
                json={"current_password": temp_pw, "new_password": f"PermPass#{tag}9!"},
            )
            assert r_pw_act.status_code == 200 and r_pw_act.json()["must_change_password"] is False
            assert (await client.post("/api/v1/auth/login", json={"email": emp2_email, "password": temp_pw})).status_code == 401
            assert (await client.post("/api/v1/auth/login", json={"email": emp2_email, "password": f"PermPass#{tag}9!"})).status_code == 200

            # 13. HR recovery resets emp to temp password & blocks Google login until re-activated
            new_tmp = f"Recov#{tag}8!"
            await reset_user_password(admin, emp.id, temp_password=new_tmp, hash_fn=hash_password)
            assert (await client.post("/api/v1/auth/google/login", json={"credential": "tok-emp-valid"})).status_code == 403
            r_rec = await client.post("/api/v1/auth/login", json={"email": emp_email, "password": new_tmp})
            assert r_rec.status_code == 200 and r_rec.json()["must_change_password"] is True

            # 14. Inactive linked user is rejected on Google login
            async with get_session() as s:
                u = await s.get(User, emp.id)
                u.is_active = False
                u.employment_status = "inactive"
            assert (await client.post("/api/v1/auth/google/login", json={"credential": "tok-emp-valid"})).status_code == 403

            # 15. Audit log recorded Google activation without storing tokens
            async with get_session() as s:
                logs = (
                    await s.execute(
                        select(AuditLog).where(
                            AuditLog.target_user_id == emp.id,
                            AuditLog.action == "account_activated_google",
                        )
                    )
                ).scalars().all()
                assert len(logs) == 1
                assert "tok-emp-valid" not in str(logs[0].changes)


@needs_db
async def test_existing_activated_users_link_all_four_roles_and_recovery_revokes(schema, google_cfg):
    tag = uuid.uuid4().hex[:6].upper()
    pw = f"PermPass#{tag}9!"

    users = {}
    for role, prefix in (("hr_admin", "XA"), ("dept_hr", "XH"), ("manager", "XM"), ("employee", "XE")):
        email = f"link.{role}.{tag.lower()}@test.io"
        u = await create_user(
            name=f"Link {role} {tag}",
            email=email,
            password_hash=hash_password(pw),
            role=role,
            department="Executive" if role == "hr_admin" else f"Dept{tag}",
            employee_id=f"{prefix}{tag}",
            joining_date=date(2025, 1, 1),
            employment_status="confirmed",
            probation_status="completed",
            must_change_password=False,
        )
        users[role] = u

    tokens = {
        f"tok-{r}": {
            "sub": f"gsub-{r}-{tag}",
            "email": users[r].email,
            "email_verified": True,
            "iss": "https://accounts.google.com",
        }
        for r in users
    }
    tokens["tok-mismatch"] = {
        "sub": f"gsub-mismatch-{tag}",
        "email": f"other.{tag.lower()}@test.io",
        "email_verified": True,
        "iss": "https://accounts.google.com",
    }
    tokens["tok-replace"] = {
        "sub": f"gsub-replace-{tag}",
        "email": users["employee"].email,
        "email_verified": True,
        "iss": "https://accounts.google.com",
    }

    with patch("google.oauth2.id_token.verify_oauth2_token", side_effect=_fake_verify(tokens)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Unauthenticated prepare/link rejected
            assert (await client.post("/api/v1/auth/google/link/prepare", json={"current_password": pw})).status_code == 401
            assert (await client.post("/api/v1/auth/google/link", json={"credential": "tok-employee", "link_token": "x" * 20})).status_code == 401

            # Verify improved "Google account not linked" message
            r_nl = await client.post("/api/v1/auth/google/login", json={"credential": "tok-hr_admin"})
            assert r_nl.status_code == 403
            assert "link your google account from your profile" in r_nl.json()["detail"].lower()

            # All 4 roles link successfully while preserving permanent password
            for role in ("hr_admin", "dept_hr", "manager", "employee"):
                u = users[role]
                tok_ws = (await client.post("/api/v1/auth/login", json={"email": u.email, "password": pw})).json()["token"]
                hdr = {"Authorization": f"Bearer {tok_ws}"}

                # Wrong current password rejected
                assert (await client.post("/api/v1/auth/google/link/prepare", headers=hdr, json={"current_password": "WrongPassword!"})).status_code == 401

                # Prepare single-use linking token
                r_prep = await client.post("/api/v1/auth/google/link/prepare", headers=hdr, json={"current_password": pw})
                assert r_prep.status_code == 200, r_prep.text
                link_tok = r_prep.json()["link_token"]

                # Link token cannot be used as workspace token
                assert (await client.get("/api/v1/leaves/balances", headers={"Authorization": f"Bearer {link_tok}"})).status_code == 403

                # Confirm link (for employee, test mismatched email consumes token first!)
                if role == "employee":
                    assert (await client.post("/api/v1/auth/google/link", headers=hdr, json={"credential": "tok-mismatch", "link_token": link_tok})).status_code == 403
                    # Replay of consumed token fails
                    assert (await client.post("/api/v1/auth/google/link", headers=hdr, json={"credential": "tok-employee", "link_token": link_tok})).status_code == 401
                    link_tok = (await client.post("/api/v1/auth/google/link/prepare", headers=hdr, json={"current_password": pw})).json()["link_token"]

                r_link = await client.post("/api/v1/auth/google/link", headers=hdr, json={"credential": f"tok-{role}", "link_token": link_tok})
                assert r_link.status_code == 200, r_link.text
                assert r_link.json()["google_linked"] is True
                assert r_link.json()["user"]["password_enabled"] is True
                assert r_link.json()["user"]["role"] == role

                # Replay of used link token rejected
                assert (await client.post("/api/v1/auth/google/link", headers=hdr, json={"credential": f"tok-{role}", "link_token": link_tok})).status_code in (401, 409)

                # Unauthorized replacement / re-link rejected
                assert (await client.post("/api/v1/auth/google/link/prepare", headers=hdr, json={"current_password": pw})).status_code == 409

                # Permanent password STILL works
                r_pw = await client.post("/api/v1/auth/login", json={"email": u.email, "password": pw})
                assert r_pw.status_code == 200 and r_pw.json()["user"]["google_linked"] is True

                # Direct Google login ALSO works
                r_gl = await client.post("/api/v1/auth/google/login", json={"credential": f"tok-{role}"})
                assert r_gl.status_code == 200 and r_gl.json()["user"]["role"] == role

            # HR-assisted recovery revokes employee's Google link!
            new_tmp = f"Recov#{tag}7!"
            await reset_user_password(users["hr_admin"], users["employee"].id, temp_password=new_tmp, hash_fn=hash_password)
            async with get_session() as s:
                reloaded = await s.get(User, users["employee"].id)
                assert reloaded.google_sub is None
                assert reloaded.google_linked_at is None
                assert reloaded.must_change_password is True
            # Old Google identity cannot log in after recovery
            assert (await client.post("/api/v1/auth/google/login", json={"credential": "tok-employee"})).status_code == 403
            # Audit log recorded google_account_linked + google_link_revoked
            async with get_session() as s:
                linked_logs = (await s.execute(select(AuditLog).where(AuditLog.target_user_id == users["employee"].id, AuditLog.action == "google_account_linked"))).scalars().all()
                reset_logs = (await s.execute(select(AuditLog).where(AuditLog.target_user_id == users["employee"].id, AuditLog.action == "password_reset"))).scalars().all()
                assert len(linked_logs) == 1
                assert len(reset_logs) == 1 and reset_logs[0].changes.get("google_link_revoked") == {"before": True, "after": False}
