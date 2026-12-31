"""Secure initial HR Admin bootstrap script (Phase G5).

Reads `ADMIN_EMAIL`, `ADMIN_PASSWORD`, and `ADMIN_NAME` from environment / `.env`,
or prompts securely via interactive terminal if missing. Hashes credentials with
scrypt, sets `must_change_password=True` by default, initializes leave balances,
and is idempotent across repeated runs (never creates duplicate HR Admins or logs
passwords).

Usage:
    python -m scripts.bootstrap_hr_admin
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from sqlalchemy import func, select

from app.config import get_settings
from app.logging_config import logger
from app.security import hash_password
from core.timeutil import reference_today
from db.bootstrap import init_schema
from db.leave_repository import initialize_leave_balances_in_session
from db.models import User
from db.session import engine, get_session
from db.user_repository import create_user


def _resolve_credentials() -> tuple[str, str, str]:
    cur = get_settings()
    email = (cur.admin_email or "").strip()
    password = cur.admin_password or ""
    name = (cur.admin_name or "HR Admin").strip() or "HR Admin"

    if not email:
        if not sys.stdin.isatty():
            raise RuntimeError("ADMIN_EMAIL is not configured and stdin is non-interactive.")
        email = input("Initial HR Admin email: ").strip()
    if not password:
        if not sys.stdin.isatty():
            raise RuntimeError("ADMIN_PASSWORD is not configured and stdin is non-interactive.")
        password = getpass.getpass("Initial HR Admin password (min 8 chars): ")
    if not email or "@" not in email:
        raise ValueError("A valid HR Admin email address is required.")
    if len(password) < 8:
        raise ValueError("Initial HR Admin password must be at least 8 characters long.")
    return email, password, name


async def bootstrap_initial_hr_admin(*, force_password_change: bool = True) -> dict[str, object]:
    await init_schema()

    async with get_session() as session:
        existing_admin = (
            await session.execute(
                select(User).where(User.role == "hr_admin").order_by(User.created_at.asc()).limit(1)
            )
        ).scalars().first()
        if existing_admin:
            logger.info(
                f"HR Admin bootstrap skipped cleanly: active/existing HR Admin already present ({existing_admin.email})."
            )
            return {
                "created": False,
                "email": existing_admin.email,
                "employee_id": existing_admin.employee_id,
                "must_change_password": bool(existing_admin.must_change_password),
            }

    email, password, name = _resolve_credentials()
    async with get_session() as session:
        dup_email = (
            await session.execute(select(User.id).where(func.lower(User.email) == email.lower()))
        ).scalar_one_or_none()
        if dup_email:
            raise ValueError(f"Cannot bootstrap HR Admin: user with email '{email}' already exists with a non-admin role.")

    pw_hash = hash_password(password)
    del password  # do not retain plaintext credential in local scope

    admin_user = await create_user(
        name=name,
        email=email,
        password_hash=pw_hash,
        role="hr_admin",
        department="Executive",
        job_title="HR Admin",
        employment_type="permanent",
        employment_status="confirmed",
        probation_status="completed",
        joining_date=reference_today(),
        is_active=True,
        must_change_password=force_password_change,
    )
    async with get_session() as session:
        await initialize_leave_balances_in_session(session, admin_user)

    logger.info(
        f"Bootstrapped initial HR Admin {admin_user.email} (employee_id={admin_user.employee_id}, must_change_password={force_password_change})."
    )
    return {
        "created": True,
        "email": admin_user.email,
        "employee_id": admin_user.employee_id,
        "must_change_password": bool(admin_user.must_change_password),
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap single initial HR Admin account securely.")
    parser.add_argument(
        "--no-force-change",
        action="store_true",
        help="Do not require password change on first login (default requires change).",
    )
    args = parser.parse_args()
    res = await bootstrap_initial_hr_admin(force_password_change=not args.no_force_change)
    print(res)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
