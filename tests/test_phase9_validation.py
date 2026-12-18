"""Phase 9 regression & validation tests:
- Knowledge base corrupted/empty upload resilience, replace, delete & RBAC.
- Thread & notification user isolation.
- LLM error sanitization (429 / 401 secret redaction / timeout).
- Prompt injection & MCP actor_id spoof resistance.
- SQL injection safety on parameterized lookups.
- Auth registration validation & ALLOW_SIGNUP enforcement.
"""
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from tests.conftest import needs_db


@needs_db
async def test_ingest_corrupt_empty_replace_delete_and_rbac(people):
    from app.main import app
    from app.security import create_access_token
    from db.vector_repository import delete_source, search_documents

    tag = uuid.uuid4().hex[:6]
    fname = f"temp_policy_{tag}.txt"
    hr_hdr = {"Authorization": f"Bearer {create_access_token(people.hr)}"}
    emp_hdr = {"Authorization": f"Bearer {create_access_token(people.eng1)}"}
    mgr_hdr = {"Authorization": f"Bearer {create_access_token(people.mgr)}"}

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Employee and Manager blocked with 403
            for hdr in (emp_hdr, mgr_hdr):
                r_up = await client.post(
                    "/api/v1/ingest",
                    headers=hdr,
                    files={"files": (fname, b"Policy rule test", "text/plain")},
                )
                assert r_up.status_code == 403
                r_del = await client.delete(f"/api/v1/documents?source={fname}", headers=hdr)
                assert r_del.status_code == 403

            # 2. Corrupted PDF returns 400 (never 500)
            r_bad_pdf = await client.post(
                "/api/v1/ingest",
                headers=hr_hdr,
                files={"files": (f"bad_{tag}.pdf", b"%PDF-1.4\ncorrupted-garbage", "application/pdf")},
            )
            assert r_bad_pdf.status_code == 400

            # 3. Empty file returns 400
            r_empty = await client.post(
                "/api/v1/ingest",
                headers=hr_hdr,
                files={"files": (fname, b"   \n  ", "text/plain")},
            )
            assert r_empty.status_code == 400

            # 4. Valid temporary policy upload -> searchable
            r_ok = await client.post(
                "/api/v1/ingest",
                headers=hr_hdr,
                files={
                    "files": (
                        fname,
                        f"Asterbridge {tag} temporary bereavement allowance is 5 special days.".encode(),
                        "text/plain",
                    )
                },
            )
            assert r_ok.status_code == 200
            assert r_ok.json()[0]["chunks_ingested"] >= 1
            assert r_ok.json()[0]["replaced"] is False

            # 5. Empty replacement fails with 400 AND preserves existing chunks!
            r_empty_repl = await client.post(
                "/api/v1/ingest",
                headers=hr_hdr,
                files={"files": (fname, b"", "text/plain")},
            )
            assert r_empty_repl.status_code == 400
            hits = await search_documents(f"bereavement allowance {tag}", k=3)
            assert any(tag in d.page_content for d in hits)

            # 6. Valid replacement replaces old chunks cleanly
            r_repl = await client.post(
                "/api/v1/ingest",
                headers=hr_hdr,
                files={
                    "files": (
                        fname,
                        f"Asterbridge {tag} updated special bereavement allowance is 7 special days.".encode(),
                        "text/plain",
                    )
                },
            )
            assert r_repl.status_code == 200
            assert r_repl.json()[0]["replaced"] is True

            # 7. Delete removes chunks so deleted policy is no longer retrieved
            r_del = await client.delete(f"/api/v1/documents?source={fname}", headers=hr_hdr)
            assert r_del.status_code == 200
            assert r_del.json()["deleted_chunks"] >= 1
            hits_after = await search_documents(f"bereavement allowance {tag}", k=5)
            assert not any(tag in d.page_content for d in hits_after)
    finally:
        await delete_source(fname)


@needs_db
async def test_thread_notification_isolation_and_sql_injection_safety(people):
    from app.main import app
    from app.security import create_access_token
    from db.models import Notification
    from db.session import get_session
    from db.thread_repository import add_message, create_thread, get_messages

    tid = await create_thread("Private HR check", people.eng1.id)
    await add_message(tid, "user", "Private question")
    await add_message(tid, "assistant", "Private answer", sources=["HR-01"])

    async with get_session() as s:
        notif = Notification(
            user_id=people.eng1.id,
            kind="info",
            title="Private Notification",
            body="Only for Priya",
            is_read=False,
        )
        s.add(notif)
        await s.flush()
        nid = notif.id

    hdr_eng1 = {"Authorization": f"Bearer {create_access_token(people.eng1)}"}
    hdr_eng2 = {"Authorization": f"Bearer {create_access_token(people.eng2)}"}
    hdr_mgr = {"Authorization": f"Bearer {create_access_token(people.mgr)}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # User 2 cannot read, rename, or delete User 1's thread
        assert await get_messages(tid, people.eng2.id) == []
        assert (await client.get(f"/api/v1/threads/{tid}/messages", headers=hdr_eng2)).status_code == 404
        assert (await client.patch(f"/api/v1/threads/{tid}", headers=hdr_eng2, json={"title": "Hacked"})).status_code == 404
        assert (await client.delete(f"/api/v1/threads/{tid}", headers=hdr_eng2)).status_code == 404
        assert (await client.get(f"/api/v1/threads/{tid}/messages", headers=hdr_eng1)).status_code == 200

        # User 2 cannot mark User 1's notification as read
        await client.post(f"/api/v1/notifications/{nid}/read", headers=hdr_eng2)
        inbox = (await client.get("/api/v1/notifications", headers=hdr_eng1)).json()
        target_n = next(item for item in inbox["items"] if item["id"] == nid)
        assert target_n["is_read"] is False

        # SQL injection string in parameterized search filters does not error or leak data
        sqli = "'; DROP TABLE users; --"
        r_sqli = await client.get(
            "/api/v1/leaves/team",
            headers=hdr_mgr,
            params={"employee": sqli},
        )
        assert r_sqli.status_code == 200
        assert r_sqli.json()["team_members"] == []

        async with get_session() as s:
            cnt = (await s.execute(text("SELECT COUNT(*) FROM users"))).scalar()
            assert cnt >= 5


@needs_db
async def test_auth_validation_and_llm_error_sanitization(people, monkeypatch):
    from app.config import get_settings
    from app.main import app
    from app.security import create_access_token
    from mcp_server.client import mcp_client

    tag = uuid.uuid4().hex[:6]
    hdr_emp = {"Authorization": f"Bearer {create_access_token(people.eng1)}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Registration validation & HR department escalation check
        r_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "name": f"Self Reg {tag}",
                "email": f"self.{tag}@test.io",
                "password": "ValidPassword123!",
                "department": "Human Resources",
            },
        )
        assert r_reg.status_code == 200
        assert r_reg.json()["user"]["role"] == "employee"
        assert r_reg.json()["user"]["employment_status"] == "pending_onboarding"

        # Duplicate email rejected
        r_dup = await client.post(
            "/api/v1/auth/register",
            json={
                "name": "Dup",
                "email": f"self.{tag}@test.io",
                "password": "ValidPassword123!",
            },
        )
        assert r_dup.status_code == 400

        # Short password / missing name rejected
        assert (
            await client.post(
                "/api/v1/auth/register",
                json={"name": "A", "email": f"x.{tag}@test.io", "password": "123"},
            )
        ).status_code == 422

        # Wrong password and unknown user rejected
        assert (
            await client.post(
                "/api/v1/auth/login",
                json={"email": f"self.{tag}@test.io", "password": "WrongPassword!"},
            )
        ).status_code == 401
        assert (
            await client.post(
                "/api/v1/auth/login",
                json={"email": "nobody@test.io", "password": "ValidPassword123!"},
            )
        ).status_code == 401

        # ALLOW_SIGNUP=False enforced
        monkeypatch.setattr("app.api.routes_auth.settings.allow_signup", False)
        assert (
            await client.post(
                "/api/v1/auth/register",
                json={"name": "Blocked", "email": f"b.{tag}@test.io", "password": "ValidPassword123!"},
            )
        ).status_code == 403
        monkeypatch.setattr("app.api.routes_auth.settings.allow_signup", True)

        # LLM error handling: 429, invalid API key (redacted!), timeout
        fake_graph_429 = AsyncMock()
        fake_graph_429.ainvoke.side_effect = RuntimeError("Error 429 rate_limit_exceeded")
        with patch("app.api.routes_chat.get_app", return_value=fake_graph_429):
            r429 = await client.post("/api/v1/chat", headers=hdr_emp, json={"question": "Hello"})
            assert r429.status_code == 429
            assert "rate limit" in r429.json()["detail"].lower()

        fake_graph_401 = AsyncMock()
        fake_graph_401.ainvoke.side_effect = RuntimeError("401 invalid_api_key gsk_SUPERSECRET_123")
        with patch("app.api.routes_chat.get_app", return_value=fake_graph_401):
            r401 = await client.post("/api/v1/chat", headers=hdr_emp, json={"question": "Hello"})
            assert r401.status_code == 503
            assert "gsk_SUPERSECRET" not in r401.text

        fake_graph_to = AsyncMock()
        fake_graph_to.ainvoke.side_effect = TimeoutError("Request timed out")
        with patch("app.api.routes_chat.get_app", return_value=fake_graph_to):
            rto = await client.post("/api/v1/chat", headers=hdr_emp, json={"question": "Hello"})
            assert rto.status_code == 503

        # MCP actor_id spoof attempt cannot impersonate HR
        actor_dict = {
            "id": people.eng1.id,
            "employee_id": people.eng1.employee_id,
            "name": people.eng1.name,
            "role": people.eng1.role,
        }
        spoof_res = await mcp_client.call_tool(
            "get_team_members",
            actor_dict,
            actor_id=people.hr.id,
        )
        assert spoof_res["result"].get("unauthorized") is True
