"""Idempotent schema setup + first-run seeding. Runs on every app start.

`Base.metadata.create_all` only creates *missing* tables, so columns added in
later versions are applied with `ADD COLUMN IF NOT EXISTS` before or after
`create_all`. Existing users, tasks, notifications, and chat history are preserved.
"""
import json
from pathlib import Path
from typing import Any, Dict, List

from sqlalchemy import func, select, text

from app.config import get_settings, settings
from app.logging_config import logger
from app.security import hash_password
from core.timeutil import parse_date, reference_today
from db.leave_repository import ensure_leave_balance, initialize_leave_balances_in_session
from db.models import Base, LeaveRequest, User
from db.session import engine, get_session
from db.user_repository import create_user, derive_probation_status, get_user_by_email, update_user

_PRE_CREATE_USER_MIGRATIONS = [
    """
    DO $$ BEGIN
        IF to_regclass('public.users') IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_users_employee_id') THEN
            IF EXISTS (SELECT 1 FROM pg_class WHERE relname = 'ix_users_employee_id') THEN
                ALTER TABLE users ADD CONSTRAINT uq_users_employee_id UNIQUE USING INDEX ix_users_employee_id;
            ELSE
                ALTER TABLE users ADD CONSTRAINT uq_users_employee_id UNIQUE (employee_id);
            END IF;
        END IF;
    END $$;
    """,
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS manager_id VARCHAR REFERENCES users(employee_id)",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS department_id VARCHAR",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS office VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS employment_type VARCHAR NOT NULL DEFAULT 'permanent'",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS employment_status VARCHAR NOT NULL DEFAULT 'pending_onboarding'",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS probation_status VARCHAR NOT NULL DEFAULT 'pending'",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS joining_date DATE",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS remote_compatible BOOLEAN NOT NULL DEFAULT TRUE",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS password_changed_at TIMESTAMPTZ",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS google_sub VARCHAR",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS google_linked_at TIMESTAMPTZ",
    "ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 1",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_google_sub ON users (google_sub) WHERE google_sub IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_users_manager_id ON users (manager_id)",
    "CREATE INDEX IF NOT EXISTS ix_users_department_id ON users (department_id)",
]

_POST_CREATE_MIGRATIONS = [
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_departments_name_ci ON departments (lower(name))",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_departments_code_ci ON departments (lower(code))",
    """
    DO $$ BEGIN
        IF to_regclass('public.users') IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_users_department_id') THEN
            ALTER TABLE users ADD CONSTRAINT fk_users_department_id FOREIGN KEY (department_id) REFERENCES departments(id);
        END IF;
    END $$;
    """,
    "UPDATE users SET role = 'dept_hr' WHERE role = 'hr'",
    """
    DO $$ BEGIN
        IF to_regclass('public.users') IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_users_role') THEN
            ALTER TABLE users ADD CONSTRAINT ck_users_role CHECK (role IN ('hr_admin', 'dept_hr', 'manager', 'employee'));
        END IF;
    END $$;
    """,
    "ALTER TABLE threads ADD COLUMN IF NOT EXISTS user_id VARCHAR",
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS tool_used VARCHAR",
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS tool_result JSON",
    "CREATE INDEX IF NOT EXISTS ix_threads_user_id ON threads (user_id)",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS applicant_role VARCHAR",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS department_id VARCHAR REFERENCES departments(id)",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS hr_approver_id VARCHAR REFERENCES users(employee_id)",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS admin_approver_id VARCHAR REFERENCES users(employee_id)",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS comp_off_allocations JSON",
    "CREATE INDEX IF NOT EXISTS ix_leave_requests_department_id ON leave_requests (department_id)",
    "CREATE INDEX IF NOT EXISTS ix_leave_requests_hr_approver_id ON leave_requests (hr_approver_id)",
    "CREATE INDEX IF NOT EXISTS ix_leave_requests_admin_approver_id ON leave_requests (admin_approver_id)",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS requires_hr_approval BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS approval_stage VARCHAR NOT NULL DEFAULT 'pending_manager'",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS manager_decision VARCHAR",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS manager_decided_by VARCHAR",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS manager_decided_at TIMESTAMPTZ",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS hr_decision VARCHAR",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS hr_decided_by VARCHAR",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS hr_decided_at TIMESTAMPTZ",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS hr_remarks TEXT",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS admin_decision VARCHAR",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS admin_decided_by VARCHAR",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS admin_decided_at TIMESTAMPTZ",
    "ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS admin_remarks TEXT",
    "CREATE INDEX IF NOT EXISTS ix_leave_requests_approval_stage ON leave_requests (approval_stage)",
    "UPDATE leave_requests SET approval_stage = 'completed', manager_decision = 'approved' WHERE status = 'approved' AND approval_stage = 'pending_manager'",
    "UPDATE leave_requests SET approval_stage = 'rejected', manager_decision = 'rejected' WHERE status = 'rejected' AND approval_stage = 'pending_manager'",
    "UPDATE leave_requests SET approval_stage = 'cancelled' WHERE status = 'cancelled' AND approval_stage = 'pending_manager'",
    "UPDATE users SET is_active = FALSE WHERE employment_status = 'inactive' AND is_active IS TRUE",
    "ALTER TABLE audit_logs ALTER COLUMN target_user_id DROP NOT NULL",
    "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS target_department_id VARCHAR REFERENCES departments(id)",
    "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS entity_type VARCHAR NOT NULL DEFAULT 'user'",
    "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS entity_id VARCHAR",
    "CREATE INDEX IF NOT EXISTS ix_audit_logs_target_department_id ON audit_logs (target_department_id)",
    "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS reference_id VARCHAR",
    "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS dedup_key VARCHAR",
    "CREATE INDEX IF NOT EXISTS ix_notifications_reference_id ON notifications (reference_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_user_dedup ON notifications (user_id, dedup_key) WHERE dedup_key IS NOT NULL",
    "CREATE SEQUENCE IF NOT EXISTS leave_request_id_seq START WITH 4",
    """
    DO $$
    DECLARE max_num INTEGER;
    BEGIN
        SELECT COALESCE(MAX(CAST(substring(request_id FROM '(\\d+)$') AS INTEGER) % 1000), 3)
        INTO max_num
        FROM leave_requests
        WHERE request_id ~ '^LV-[0-9]{2}[0-9]{3,}$';
        IF max_num >= 3 THEN
            PERFORM setval('leave_request_id_seq', GREATEST(max_num, (SELECT last_value FROM leave_request_id_seq)), true);
        END IF;
    END $$;
    """,
]

_SYSTEM_ROLE_MAP = {
    "employee": "employee",
    "manager": "manager",
    "hr_approver": "dept_hr",
    "finance_approver": "manager",
}


def _dataset_path() -> Path:
    base = Path(settings.intellihr_data_dir)
    if not base.is_absolute():
        base = Path(__file__).resolve().parent.parent / base
    return base


def _load_seed_payload() -> Dict[str, Any]:
    seed_file = _dataset_path() / "mcp_seed_data" / "synthetic_hr_records.json"
    if not seed_file.exists():
        logger.warning(f"Seed data file not found at {seed_file}; skipping Asterbridge demo import.")
        return {}
    return json.loads(seed_file.read_text(encoding="utf-8"))


async def init_schema() -> None:
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        for stmt in _PRE_CREATE_USER_MIGRATIONS:
            await conn.execute(text(stmt))
        await conn.run_sync(Base.metadata.create_all)
        for stmt in _POST_CREATE_MIGRATIONS:
            await conn.execute(text(stmt))
    logger.info("Database schema ready.")


async def seed_asterbridge_data(password_plain: str) -> Dict[str, int]:
    """Idempotently import Asterbridge employees, leave balances, and leave requests."""
    payload = _load_seed_payload()
    if not payload:
        return {"employees_created": 0, "balances_created": 0, "requests_created": 0}

    pw_hash = hash_password(password_plain)
    employees: List[Dict[str, Any]] = payload.get("employees", [])
    # Insert top-level managers/approvers first so manager_id FKs resolve cleanly.
    ordered = sorted(employees, key=lambda e: (0 if not e.get("manager_id") else 1, e["employee_id"]))

    emp_created = 0
    for emp in ordered:
        eid = emp["employee_id"].strip()
        email = emp["email"].strip().lower()
        role = _SYSTEM_ROLE_MAP.get(emp.get("system_role", "employee"), "employee")
        etype = emp.get("employment_type", "permanent")
        estatus = emp.get("employment_status", "confirmed")
        pstatus = derive_probation_status(etype, estatus)
        jdate = parse_date(emp.get("joining_date"))

        async with get_session() as session:
            existing = (
                await session.execute(
                    select(User).where(
                        (User.employee_id == eid) | (func.lower(User.email) == email)
                    )
                )
            ).scalar_one_or_none()

        if existing:
            # Never overwrite existing passwords or real user accounts; only fill blank HR fields.
            if existing.employee_id == eid and existing.joining_date is None and jdate is not None:
                await update_user(
                    existing.id,
                    manager_id=emp.get("manager_id"),
                    office=emp.get("office", ""),
                    employment_type=etype,
                    employment_status=estatus,
                    probation_status=pstatus,
                    joining_date=jdate,
                    remote_compatible=emp.get("remote_compatible", True),
                )
            continue

        await create_user(
            employee_id=eid,
            name=emp["name"],
            email=email,
            password_hash=pw_hash,
            role=role,
            department=emp.get("department", "General"),
            job_title=emp.get("job_title", ""),
            manager_id=emp.get("manager_id"),
            office=emp.get("office", ""),
            employment_type=etype,
            employment_status=estatus,
            probation_status=pstatus,
            joining_date=jdate,
            remote_compatible=emp.get("remote_compatible", True),
        )
        emp_created += 1

    bal_created = 0
    async with get_session() as session:
        for bal in payload.get("leave_balances", []):
            eid = bal["employee_id"]
            ltype = bal["leave_type"]
            yr = int(bal["year"])
            before = (
                await session.execute(
                    select(User.employee_id).where(User.employee_id == eid)
                )
            ).scalar_one_or_none()
            if not before:
                continue
            from db.models import LeaveBalance

            ex = (
                await session.execute(
                    select(LeaveBalance.id).where(
                        LeaveBalance.employee_id == eid,
                        LeaveBalance.leave_year == yr,
                        LeaveBalance.leave_type == ltype,
                    )
                )
            ).scalar_one_or_none()
            if ex is not None:
                continue
            # Preserve exact remaining/reserved snapshot; do not invent allocated/used values.
            await ensure_leave_balance(
                session,
                employee_id=eid,
                leave_type=ltype,
                leave_year=yr,
                remaining_days=float(bal["remaining_days"]),
                reserved_days=float(bal.get("reserved_days", 0.0)),
                allocated_days=None,
                used_days=None,
            )
            bal_created += 1

    req_created = 0
    async with get_session() as session:
        for req in payload.get("requests", []):
            if req.get("category") != "leave":
                continue  # Do not import WFH or travel requests into leave_requests.
            rid = req["request_id"]
            ex = (
                await session.execute(select(LeaveRequest.id).where(LeaveRequest.request_id == rid))
            ).scalar_one_or_none()
            if ex is not None:
                continue
            approvers = req.get("approver_ids") or []
            status = req.get("status", "pending")
            raw_reason = req.get("reason") or ""
            # In the seed data, rejected request LV-27003 stores rejection note in `reason`.
            mgr_remarks = raw_reason if status == "rejected" and raw_reason else None
            emp_reason = "" if status == "rejected" else raw_reason

            session.add(
                LeaveRequest(
                    request_id=rid,
                    employee_id=req["employee_id"],
                    manager_id=approvers[0] if approvers else None,
                    leave_type=req["leave_type"],
                    start_date=parse_date(req["start_date"]),
                    end_date=parse_date(req["end_date"]),
                    working_days=float(req["working_days"]),
                    reason=emp_reason,
                    status=status,
                    manager_remarks=mgr_remarks,
                    submitted_date=parse_date(req["submitted_on"]),
                )
            )
            req_created += 1

    return {
        "employees_created": emp_created,
        "balances_created": bal_created,
        "requests_created": req_created,
    }


async def seed_users() -> None:
    """Ensure the single environment-configured HR Admin exists and stays protected.

    Does NOT automatically create departments, Department HR users, managers,
    employees, or legacy Asterbridge demo records.
    """
    cur = get_settings()
    if cur.admin_email and cur.admin_password:
        existing = await get_user_by_email(cur.admin_email)
        if existing:
            # Ensure protection/active status without resetting password or forcing off must_change_password.
            needs_repair = (
                existing.role != "hr_admin"
                or not existing.is_active
                or existing.employment_status == "inactive"
            )
            if needs_repair:
                await update_user(
                    existing.id,
                    allow_structural_change=True,
                    role="hr_admin",
                    is_active=True,
                    employment_status="confirmed",
                    probation_status="completed",
                )
            admin_user = await get_user_by_email(cur.admin_email)
        else:
            password_hash = hash_password(cur.admin_password)
            ref_today = reference_today()
            admin_user = await create_user(
                name=cur.admin_name or "HR Admin",
                email=cur.admin_email,
                password_hash=password_hash,
                role="hr_admin",
                department="Executive",
                job_title="HR Admin",
                employment_type="permanent",
                employment_status="confirmed",
                probation_status="completed",
                joining_date=ref_today,
                is_active=True,
                must_change_password=False,
            )
        if admin_user and admin_user.joining_date:
            async with get_session() as session:
                await initialize_leave_balances_in_session(session, admin_user)
        logger.info(f"Ensured configured HR Admin {cur.admin_email}")
    else:
        logger.warning("ADMIN_EMAIL / ADMIN_PASSWORD not configured; skipping HR Admin bootstrap.")
