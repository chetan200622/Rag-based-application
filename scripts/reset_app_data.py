"""Safely clear legacy application data while preserving the HR knowledge base (`documents`).

Deletes rows in foreign-key-safe order inside a single transaction, then runs
`init_schema()` to ensure all four-role schema migrations, constraints, sequences,
and indexes are applied.

Usage:
    python -m scripts.reset_app_data --confirm-reset
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import text

from app.logging_config import logger
from db.bootstrap import init_schema
from db.session import engine

_CLEAR_ORDER = [
    "messages",
    "pending_action_confirmations",
    "threads",
    "notifications",
    "tasks",
    "audit_logs",
    "leave_requests",
    "leave_balances",
]


async def reset_application_data(*, preserve_documents: bool = True) -> dict[str, int]:
    if not preserve_documents:
        raise ValueError("Knowledge base preservation is mandatory during Phase G reset.")

    deleted: dict[str, int] = {}
    async with engine.begin() as conn:
        existing_tables = set(
            (
                await conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
                )
            )
            .scalars()
            .all()
        )
        for tbl in _CLEAR_ORDER:
            if tbl in existing_tables:
                res = await conn.execute(text(f'DELETE FROM "{tbl}"'))
                deleted[tbl] = int(res.rowcount or 0)

        # Break circular department<->user references before removing users & departments
        if "departments" in existing_tables:
            await conn.execute(text("UPDATE departments SET hr_user_id = NULL, created_by = NULL"))
        if "users" in existing_tables:
            user_cols = set(
                (
                    await conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='users'"
                        )
                    )
                )
                .scalars()
                .all()
            )
            sets = [c + " = NULL" for c in ("manager_id", "department_id") if c in user_cols]
            if sets:
                await conn.execute(text(f"UPDATE users SET {', '.join(sets)}"))
            res_u = await conn.execute(text("DELETE FROM users"))
            deleted["users"] = int(res_u.rowcount or 0)
        if "departments" in existing_tables:
            res_d = await conn.execute(text("DELETE FROM departments"))
            deleted["departments"] = int(res_d.rowcount or 0)

        # Reset sequences cleanly where applicable
        for seq_name, start_val in (("leave_request_id_seq", 1), ("tasks_id_seq", 1), ("notifications_id_seq", 1), ("messages_id_seq", 1), ("audit_logs_id_seq", 1)):
            has_seq = (await conn.execute(text("SELECT to_regclass(:s)"), {"s": seq_name})).scalar()
            if has_seq:
                await conn.execute(text(f"ALTER SEQUENCE {seq_name} RESTART WITH {start_val}"))

    await init_schema()
    return deleted


async def main() -> None:
    parser = argparse.ArgumentParser(description="Clean application data while preserving documents.")
    parser.add_argument(
        "--confirm-reset",
        action="store_true",
        help="Required flag confirming deletion of application records (knowledge base preserved).",
    )
    args = parser.parse_args()
    if not args.confirm_reset:
        print("Refusing to reset without --confirm-reset flag.", file=sys.stderr)
        sys.exit(2)

    deleted = await reset_application_data(preserve_documents=True)
    logger.info(f"Application data reset complete (documents preserved). Deleted rows: {deleted}")
    print("Deleted application rows:", deleted)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
