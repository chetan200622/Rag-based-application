"""Phase 1 MCP read/write service wrappers reusing existing repositories & single-use confirmations.

No business logic is duplicated here: every operation delegates directly to:
  - `db.department_repository`
  - `db.user_repository`
  - `db.task_repository`
  - `core.leave_policy`
  - `db.leave_workflow_service.create_pending_confirmation` / `PendingActionConfirmation`
"""
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import func, select, update

from core.leave_policy import COMMON_HOLIDAYS_2027, OFFICE_LOCAL_HOLIDAYS_2027, get_office_holidays_for_year
from core.timeutil import parse_date, reference_today
from db import department_repository as dept_repo
from db import task_repository as task_repo
from db import user_repository as user_repo
from db.leave_workflow_service import canonical_payload_hash, create_pending_confirmation
from db.models import Department, Notification, PendingActionConfirmation, Task, User
from db.session import get_session

# Strict allow-list for chatbot employee profile updates (never role, password, google_sub, manager_id, dept).
PROFILE_UPDATE_ALLOWLIST = ("job_title", "office", "remote_compatible")
_SENSITIVE_AUDIT_KEYS = ("password", "token", "secret", "google_sub", "credential", "api_key", "hash")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _redact_audit_changes(changes: Any) -> Any:
    if isinstance(changes, dict):
        out = {}
        for k, v in changes.items():
            if any(s in str(k).lower() for s in _SENSITIVE_AUDIT_KEYS):
                out[k] = "[REDACTED]"
            else:
                out[k] = _redact_audit_changes(v)
        return out
    if isinstance(changes, list):
        return [_redact_audit_changes(x) for x in changes]
    return changes


async def _consume_confirmation(
    actor_id: str,
    action_type: str,
    confirmation_id: Optional[str],
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate and atomically claim a single-use confirmation bound to `(actor_id, action_type, payload)`.

    Returns `{"ok": True, "conf_id": ...}` or an error dict `{error, confirmation_required/duplicate_confirmation/...}`.
    """
    if not confirmation_id or not str(confirmation_id).strip():
        return {
            "confirmation_required": True,
            "error": "Explicit user confirmation is required before executing this action.",
        }

    expected_hash = canonical_payload_hash(actor_id, action_type, payload)
    now = _utc_now()
    async with get_session() as session:
        conf = (
            await session.execute(
                select(PendingActionConfirmation)
                .where(PendingActionConfirmation.id == str(confirmation_id).strip())
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not conf:
            return {"error": "Confirmation token not found or invalid.", "confirmation_invalid": True}
        if conf.user_id != actor_id:
            return {
                "error": "Unauthorized: this confirmation token belongs to another user.",
                "unauthorized": True,
            }
        if conf.action_type != action_type:
            return {"error": "Confirmation token does not match the requested action.", "confirmation_invalid": True}
        if conf.status == "consumed":
            return {
                "error": "This confirmation has already been used.",
                "duplicate_confirmation": True,
                "previous_result": conf.result_json,
            }
        if conf.status == "cancelled":
            return {"error": "This confirmation was cancelled. Please prepare a new request.", "confirmation_invalid": True}
        if conf.status == "expired" or conf.expires_at <= now:
            conf.status = "expired"
            return {"error": "This confirmation has expired. Please prepare a new request.", "confirmation_expired": True}
        if conf.payload_hash != expected_hash:
            return {
                "error": "Confirmation parameters do not match the previewed action.",
                "confirmation_mismatch": True,
            }
        return {"ok": True, "conf_id": conf.id}


async def _finalize_confirmation(conf_id: str, result: Dict[str, Any], *, succeeded: bool) -> None:
    async with get_session() as session:
        conf = await session.get(PendingActionConfirmation, conf_id)
        if conf:
            conf.status = "consumed" if succeeded else "cancelled"
            conf.result_json = result
            conf.consumed_at = _utc_now()


async def _resolve_department(actor: User, dept_ref: str) -> Dict[str, Any]:
    """Match a department by exact ID, code, or name (case-insensitive) within caller's scope."""
    q = (dept_ref or "").strip()
    if not q:
        raise dept_repo.OrgError("Please specify a department name or code.")
    depts = await dept_repo.list_departments_scoped(actor)
    q_low = q.lower()
    exact = [
        d for d in depts
        if d["id"] == q or (d.get("code") or "").lower() == q_low or (d.get("name") or "").lower() == q_low
    ]
    if len(exact) == 1:
        return exact[0]
    partial = [d for d in depts if q_low in (d.get("name") or "").lower() or q_low in (d.get("code") or "").lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(f"{d['name']} ({d['code']})" for d in partial[:5])
        raise dept_repo.OrgError(f"Multiple departments match '{q}': {names}. Please be more specific.")
    raise dept_repo.OrgError(f"Department '{q}' was not found within your authorized scope.", status_code=404)


async def _resolve_user_exact(actor: User, user_ref: str, *, role_filter: Optional[str] = None) -> User:
    """Resolve an active user by exact ID, employee_id, email, or unambiguous name."""
    q = (user_ref or "").strip()
    if not q:
        raise ValueError("Please specify the user name, employee ID, or email.")
    q_low = q.lower()
    users = await user_repo.list_users(include_inactive=False)
    if actor.role == "dept_hr":
        async with get_session() as session:
            allowed = await dept_repo.get_assigned_department_ids(session, actor.id)
        users = [u for u in users if u.department_id in allowed]
    if role_filter:
        users = [u for u in users if u.role == role_filter]

    exact = [
        u for u in users
        if u.id == q or u.employee_id.lower() == q_low or u.email.lower() == q_low or u.name.lower() == q_low
    ]
    if len(exact) == 1:
        return exact[0]
    partial = [u for u in users if q_low in u.name.lower() or q_low in u.email.lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        opts = ", ".join(f"{u.name} ({u.employee_id}, {u.role})" for u in partial[:6])
        raise ValueError(f"Multiple users match '{q}': {opts}. Please specify employee ID or email.")
    raise ValueError(f"No matching active user found for '{q}'.")


# --------------------------------------------------------------------------
# NEW MCP READ SERVICES (Phase 1)
# --------------------------------------------------------------------------


async def read_department_stats(actor: User, *, department: Optional[str] = None) -> Dict[str, Any]:
    """Retrieve live department statistics scoped to HR Admin (all) or Dept HR (assigned)."""
    if actor.role not in ("hr_admin", "dept_hr"):
        return {
            "error": "Unauthorized: only HR Admin and Department HR can view department statistics.",
            "unauthorized": True,
        }
    try:
        if department and department.strip():
            # Support comparing multiple comma-separated names (e.g. "IT, Finance")
            parts = [p.strip() for p in department.split(",") if p.strip()]
            stats_list = []
            for p in parts:
                d = await _resolve_department(actor, p)
                stats_list.append(await dept_repo.get_department_stats_scoped(actor, d["id"]))
            return {"count": len(stats_list), "departments": stats_list}

        depts = await dept_repo.list_departments_scoped(actor)
        stats_list = [await dept_repo.get_department_stats_scoped(actor, d["id"]) for d in depts]
        return {"count": len(stats_list), "departments": stats_list}
    except dept_repo.OrgError as exc:
        return {"error": str(exc), "unauthorized": exc.status_code == 403}


async def read_upcoming_holidays(
    actor: User,
    *,
    year: Optional[int] = None,
    month: Optional[int] = None,
    office: Optional[str] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Return personalized company holidays from HR-12 (never invents unsupported years)."""
    today = reference_today()
    target_year = int(year) if year is not None else (start_date.year if start_date else 2027)
    raw_off = (office or "").strip()
    if raw_off and ("{" in raw_off or "}" in raw_off or raw_off.lower() in ("me", "my", "mine", "own", "self")):
        raw_off = ""
    target_office = (raw_off or actor.office or "").strip()

    holidays, warning = get_office_holidays_for_year(target_year, target_office)
    if not holidays:
        return {
            "year": target_year,
            "office": target_office or "Unassigned",
            "holidays": [],
            "warning": warning or f"No holiday calendar is published for {target_year}.",
            "available_years": [2027],
        }

    off_key = target_office.lower()
    common_dates = set(COMMON_HOLIDAYS_2027.keys())
    items: List[Dict[str, Any]] = []
    for d, name in sorted(holidays.items()):
        if month is not None and d.month != int(month):
            continue
        if start_date and d < start_date:
            continue
        if end_date and d > end_date:
            continue
        nxt = d + timedelta(days=1)
        while nxt.weekday() >= 5 or nxt in holidays:
            nxt += timedelta(days=1)
        items.append({
            "date": d.isoformat(),
            "day": d.strftime("%A"),
            "name": name,
            "scope": "common" if d in common_dates else f"{off_key}_local",
            "next_working_day": nxt.isoformat(),
        })

    # If user asked for "upcoming" with no explicit year/month/range, show next upcoming from reference date
    if year is None and month is None and not start_date and not end_date and today.year == target_year:
        upcoming = [x for x in items if x["date"] >= today.isoformat()]
        if upcoming:
            items = upcoming

    return {
        "year": target_year,
        "office": target_office or "All common holidays (no office assigned)",
        "count": len(items),
        "holidays": items,
        "office_local_differences": {
            "visakhapatnam": [
                {"date": d.isoformat(), "name": n} for d, n in sorted(OFFICE_LOCAL_HOLIDAYS_2027["visakhapatnam"].items())
            ],
            "hyderabad": [
                {"date": d.isoformat(), "name": n} for d, n in sorted(OFFICE_LOCAL_HOLIDAYS_2027["hyderabad"].items())
            ],
        },
        "warning": warning,
        "policy_ref": "HR-12 (2027 Office Holiday Calendar v1.0)",
    }


async def read_audit_logs(
    actor: User,
    *,
    action: Optional[str] = None,
    actor_filter: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    limit: int = 25,
) -> Dict[str, Any]:
    """Retrieve redacted audit log events (strictly HR Admin only, bounded limit)."""
    if actor.role != "hr_admin":
        return {
            "error": "Unauthorized: only HR Admin can view audit logs.",
            "unauthorized": True,
        }
    capped = max(1, min(int(limit or 25), 50))
    raw_items = await dept_repo.list_audit_logs_scoped(actor, limit=250)

    out: List[Dict[str, Any]] = []
    act_q = (action or "").strip().lower()
    actor_q = (actor_filter or "").strip().lower()
    for item in raw_items:
        if act_q and act_q not in (item.get("action") or "").lower():
            continue
        if actor_q:
            a_info = item.get("actor") or {}
            blob = f"{a_info.get('name','')} {a_info.get('employee_id','')}".lower()
            if actor_q not in blob:
                continue
        c_at = item.get("created_at") or ""
        if (date_from or date_to) and c_at:
            item_d = parse_date(c_at[:10])
            if date_from and item_d and item_d < date_from:
                continue
            if date_to and item_d and item_d > date_to:
                continue
        out.append({
            **item,
            "changes": _redact_audit_changes(item.get("changes")),
        })
        if len(out) >= capped:
            break

    return {"count": len(out), "audit_logs": out}


# --------------------------------------------------------------------------
# NEW MCP WRITE SERVICES (Phase 1, confirmation-gated)
# --------------------------------------------------------------------------


async def prepare_create_department(
    actor_id: str, *, thread_id: Optional[str], name: Optional[str], code: Optional[str]
) -> Dict[str, Any]:
    actor = await user_repo.get_user_by_id(actor_id)
    if not actor or not actor.is_active or actor.employment_status == "inactive":
        return {"ok": False, "error": "Authenticated user not found or inactive."}
    if actor.role != "hr_admin":
        return {"ok": False, "unauthorized": True, "error": "Unauthorized: only HR Admin can create departments."}
    clean_name = (name or "").strip()
    clean_code = (code or "").strip().upper()
    if len(clean_name) < 2:
        return {"ok": False, "error": "Please provide a valid department name (at least 2 characters)."}
    if len(clean_code) < 2:
        return {"ok": False, "error": "Please provide a valid department code (e.g. DS101)."}

    async with get_session() as session:
        dup_n = (await session.execute(select(Department.id).where(func.lower(Department.name) == clean_name.lower()))).scalar_one_or_none()
        if dup_n:
            return {"ok": False, "error": f"A department named '{clean_name}' already exists."}
        dup_c = (await session.execute(select(Department.id).where(func.lower(Department.code) == clean_code.lower()))).scalar_one_or_none()
        if dup_c:
            return {"ok": False, "error": f"A department with code '{clean_code}' already exists."}

    payload = {"name": clean_name, "code": clean_code}
    preview_text = (
        "### Create Department Preview (Confirmation Required)\n"
        f"- **Department name:** {clean_name}\n"
        f"- **Department code:** {clean_code}\n\n"
        "No department has been created yet. Reply **Confirm** to create it, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor.id, thread_id=thread_id, action_type="create_department",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "create_department", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def create_department_tx(
    actor: User, *, name: str, code: str, confirmation_id: Optional[str] = None
) -> Dict[str, Any]:
    if actor.role != "hr_admin":
        return {"error": "Unauthorized: only HR Admin can create departments.", "unauthorized": True}
    payload = {"name": (name or "").strip(), "code": (code or "").strip().upper()}
    check = await _consume_confirmation(actor.id, "create_department", confirmation_id, payload)
    if not check.get("ok"):
        return check
    try:
        dept = await dept_repo.create_department(actor, code=payload["code"], name=payload["name"])
    except dept_repo.OrgError as exc:
        await _finalize_confirmation(check["conf_id"], {"error": str(exc)}, succeeded=False)
        return {"error": str(exc), "unauthorized": exc.status_code == 403}
    res = {"created": True, "department": dept}
    await _finalize_confirmation(check["conf_id"], res, succeeded=True)
    return res


async def prepare_assign_department_hr(
    actor_id: str, *, thread_id: Optional[str], department: Optional[str], hr_user: Optional[str]
) -> Dict[str, Any]:
    actor = await user_repo.get_user_by_id(actor_id)
    if not actor or not actor.is_active or actor.employment_status == "inactive":
        return {"ok": False, "error": "Authenticated user not found or inactive."}
    if actor.role != "hr_admin":
        return {"ok": False, "unauthorized": True, "error": "Unauthorized: only HR Admin can assign Department HR."}
    try:
        dept = await _resolve_department(actor, department or "")
        if dept.get("hr_user_id") or dept.get("hr_user"):
            return {"ok": False, "error": f"Department '{dept['name']} ({dept['code']})' already has a permanently assigned Department HR."}
        target = await _resolve_user_exact(actor, hr_user or "")
        if target.role != "dept_hr":
            return {"ok": False, "error": f"{target.name} ({target.employee_id}) has role '{target.role}'. Only active Department HR (`dept_hr`) users can be assigned."}
    except (dept_repo.OrgError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    payload = {"department_id": dept["id"], "department_name": dept["name"], "department_code": dept["code"], "hr_user_id": target.id, "hr_name": target.name, "hr_employee_id": target.employee_id}
    preview_text = (
        "### Assign Department HR Preview (Confirmation Required)\n"
        f"- **Department:** {dept['name']} ({dept['code']})\n"
        f"- **Department HR:** {target.name} ({target.employee_id}, {target.email})\n\n"
        "Department HR assignment is permanent after confirmation. Reply **Confirm** to assign, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor.id, thread_id=thread_id, action_type="assign_department_hr",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "assign_department_hr", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def assign_department_hr_tx(
    actor: User, *, department_id: str, hr_user_id: str, confirmation_payload: Dict[str, Any], confirmation_id: Optional[str] = None
) -> Dict[str, Any]:
    if actor.role != "hr_admin":
        return {"error": "Unauthorized: only HR Admin can assign Department HR.", "unauthorized": True}
    check = await _consume_confirmation(actor.id, "assign_department_hr", confirmation_id, confirmation_payload)
    if not check.get("ok"):
        return check
    try:
        dept = await dept_repo.assign_department_hr(actor, department_id, hr_user_id=hr_user_id)
    except dept_repo.OrgError as exc:
        await _finalize_confirmation(check["conf_id"], {"error": str(exc)}, succeeded=False)
        return {"error": str(exc), "unauthorized": exc.status_code == 403}
    res = {"assigned": True, "department": dept}
    await _finalize_confirmation(check["conf_id"], res, succeeded=True)
    return res


async def prepare_update_employee_profile(
    actor_id: str,
    *,
    thread_id: Optional[str],
    employee: Optional[str],
    job_title: Optional[str] = None,
    office: Optional[str] = None,
    remote_compatible: Optional[bool] = None,
) -> Dict[str, Any]:
    actor = await user_repo.get_user_by_id(actor_id)
    if not actor or not actor.is_active or actor.employment_status == "inactive":
        return {"ok": False, "error": "Authenticated user not found or inactive."}
    if actor.role not in ("hr_admin", "dept_hr"):
        return {"ok": False, "unauthorized": True, "error": "Unauthorized: only HR Admin or assigned Department HR can update employee profile fields."}

    updates: Dict[str, Any] = {}
    if job_title is not None and str(job_title).strip() != "":
        updates["job_title"] = str(job_title).strip()
    if office is not None and str(office).strip() != "":
        updates["office"] = str(office).strip()
    if remote_compatible is not None:
        updates["remote_compatible"] = bool(remote_compatible)
    if not updates:
        return {"ok": False, "error": "Please specify at least one permitted field to update: job title, office location, or remote-work compatibility."}

    try:
        target = await _resolve_user_exact(actor, employee or "")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    if actor.role == "dept_hr" and target.role in ("hr_admin", "dept_hr"):
        return {"ok": False, "unauthorized": True, "error": "Unauthorized: Department HR cannot modify HR accounts."}

    before = {k: getattr(target, k) for k in updates}
    payload = {"target_user_id": target.id, "target_name": target.name, "target_employee_id": target.employee_id, "updates": updates, "before": before}
    diff_lines = "\n".join(
        f"- **{k.replace('_', ' ').title()}:** {before[k]!r} → {updates[k]!r}" for k in updates
    )
    preview_text = (
        "### Update Employee Profile Preview (Confirmation Required)\n"
        f"- **Employee:** {target.name} ({target.employee_id})\n"
        f"{diff_lines}\n\n"
        "Reply **Confirm** to apply this update, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor.id, thread_id=thread_id, action_type="update_employee_profile",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "update_employee_profile", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def update_employee_profile_tx(
    actor: User,
    *,
    target_user_id: str,
    updates: Dict[str, Any],
    confirmation_payload: Dict[str, Any],
    confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    if actor.role not in ("hr_admin", "dept_hr"):
        return {"error": "Unauthorized: only HR Admin or assigned Department HR can update employee profiles.", "unauthorized": True}
    forbidden = [k for k in updates if k not in PROFILE_UPDATE_ALLOWLIST]
    if forbidden:
        return {"error": f"Forbidden profile field(s): {', '.join(forbidden)}.", "unauthorized": True}
    check = await _consume_confirmation(actor.id, "update_employee_profile", confirmation_id, confirmation_payload)
    if not check.get("ok"):
        return check

    async with get_session() as session:
        target = await session.get(User, target_user_id)
        if not target or not target.is_active:
            await _finalize_confirmation(check["conf_id"], {"error": "User not found or inactive."}, succeeded=False)
            return {"error": "User not found or inactive."}
        if actor.role == "dept_hr":
            allowed = await dept_repo.get_assigned_department_ids(session, actor.id)
            if target.role in ("hr_admin", "dept_hr") or not target.department_id or target.department_id not in allowed:
                await _finalize_confirmation(check["conf_id"], {"error": "Unauthorized."}, succeeded=False)
                return {"error": "Unauthorized: outside your assigned department scope.", "unauthorized": True}

    try:
        updated = await user_repo.update_user(target_user_id, actor_user_id=actor.id, **updates)
    except ValueError as exc:
        await _finalize_confirmation(check["conf_id"], {"error": str(exc)}, succeeded=False)
        return {"error": str(exc)}
    res = {
        "updated": True,
        "employee": {
            "employee_id": updated.employee_id,
            "name": updated.name,
            "job_title": updated.job_title,
            "office": updated.office,
            "remote_compatible": updated.remote_compatible,
        },
    }
    await _finalize_confirmation(check["conf_id"], res, succeeded=True)
    return res


async def prepare_mark_notifications_read(
    actor_id: str, *, thread_id: Optional[str], notification_id: Optional[int] = None, mark_all: bool = False
) -> Dict[str, Any]:
    actor = await user_repo.get_user_by_id(actor_id)
    if not actor or not actor.is_active:
        return {"ok": False, "error": "Authenticated user not found or inactive."}

    if notification_id is not None:
        async with get_session() as session:
            row = await session.get(Notification, int(notification_id))
        if not row or row.user_id != actor.id:
            return {"ok": False, "unauthorized": True, "error": f"Notification #{notification_id} was not found in your inbox."}
        payload = {"notification_id": int(notification_id), "mark_all": False}
        preview_text = (
            "### Mark Notification Read Preview (Confirmation Required)\n"
            f"- **Notification:** #{row.id} — {row.title}\n"
            f"- **Current status:** {'Already read' if row.is_read else 'Unread'}\n\n"
            "Reply **Confirm** to mark it as read, or **Cancel** to discard."
        )
    else:
        inbox = await task_repo.list_notifications(actor.id, unread_only=True, limit=50)
        unread_n = int(inbox.get("unread", inbox.get("unread_count", len(inbox.get("items") or []))) or 0)
        payload = {"notification_id": None, "mark_all": True}
        preview_text = (
            "### Mark All Notifications Read Preview (Confirmation Required)\n"
            f"- **Unread notifications to mark read:** {unread_n}\n\n"
            "Reply **Confirm** to mark all your notifications as read, or **Cancel** to discard."
        )

    conf = await create_pending_confirmation(
        user_id=actor.id, thread_id=thread_id, action_type="mark_notifications_read",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "mark_notifications_read", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def mark_notifications_read_tx(
    actor: User, *, notification_id: Optional[int] = None, mark_all: bool = False, confirmation_id: Optional[str] = None
) -> Dict[str, Any]:
    payload = {"notification_id": int(notification_id) if notification_id is not None else None, "mark_all": notification_id is None}
    check = await _consume_confirmation(actor.id, "mark_notifications_read", confirmation_id, payload)
    if not check.get("ok"):
        return check

    async with get_session() as session:
        if notification_id is not None:
            row = await session.get(Notification, int(notification_id))
            if not row or row.user_id != actor.id:
                await _finalize_confirmation(check["conf_id"], {"error": "Not found or unauthorized."}, succeeded=False)
                return {"error": f"Notification #{notification_id} was not found in your inbox.", "unauthorized": True}
            stmt = update(Notification).where(Notification.id == int(notification_id), Notification.user_id == actor.id, Notification.is_read.is_(False)).values(is_read=True)
            rc = (await session.execute(stmt)).rowcount or 0
        else:
            stmt = update(Notification).where(Notification.user_id == actor.id, Notification.is_read.is_(False)).values(is_read=True)
            rc = (await session.execute(stmt)).rowcount or 0

    res = {"marked_read": True, "affected_count": int(rc)}
    await _finalize_confirmation(check["conf_id"], res, succeeded=True)
    return res


async def prepare_assign_task(
    actor_id: str,
    *,
    thread_id: Optional[str],
    title: Optional[str],
    assignees: Optional[List[str]] = None,
    department: Optional[str] = None,
    description: str = "",
    priority: str = "medium",
    due_date: Optional[date] = None,
) -> Dict[str, Any]:
    actor = await user_repo.get_user_by_id(actor_id)
    if not actor or not actor.is_active:
        return {"ok": False, "error": "Authenticated user not found or inactive."}
    clean_title = (title or "").strip()
    if not clean_title:
        return {"ok": False, "error": "Please provide a task title."}
    pr = (priority or "medium").strip().lower()
    if pr not in ("low", "medium", "high", "urgent"):
        pr = "medium"
    if due_date and due_date < reference_today():
        return {"ok": False, "error": f"Due date {due_date.isoformat()} cannot be in the past."}

    # Preview-time RBAC validation so unauthorized assignees are rejected BEFORE confirmation.
    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        preview_recipients: List[User] = []
        for ref in assignees or []:
            m, cand = await user_repo.resolve_user(session, ref, actor_row)
            if m:
                preview_recipients.append(m)
            elif cand:
                names = ", ".join(f"{u.name} ({u.employee_id})" for u in cand[:5])
                return {"ok": False, "error": f"'{ref}' is ambiguous. Did you mean: {names}?"}
            else:
                return {"ok": False, "error": f"I couldn't find anyone matching '{ref}'."}
        if department:
            is_ev = department.strip().lower() in ("all", "everyone", "everybody", "company", "*")
            if actor_row.role == "employee":
                return {"ok": False, "unauthorized": True, "error": "Only HR or managers can assign tasks to a team."}
            if actor_row.role == "manager" and is_ev:
                return {"ok": False, "unauthorized": True, "error": "Managers can assign only to themselves and their direct reports."}
        if preview_recipients:
            try:
                await task_repo._validate_task_recipients(session, actor_row, preview_recipients)
            except task_repo.TaskError as exc:
                return {"ok": False, "unauthorized": True, "error": str(exc)}

    payload = {
        "title": clean_title,
        "assignees": assignees or [],
        "department": (department or "").strip() or None,
        "description": (description or "").strip(),
        "priority": pr,
        "due_date": due_date.isoformat() if due_date else None,
    }
    who = ", ".join(payload["assignees"]) if payload["assignees"] else (payload["department"] or "Me")
    preview_text = (
        "### Assign Task Preview (Confirmation Required)\n"
        f"- **Title:** {clean_title}\n"
        f"- **Assigned to:** {who}\n"
        f"- **Priority:** {pr.title()}\n"
        f"- **Due date:** {payload['due_date'] or 'Not set'}\n\n"
        "No task has been created yet. Reply **Confirm** to create and notify, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor.id, thread_id=thread_id, action_type="assign_task",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "assign_task", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def assign_task_tx(
    actor: User,
    *,
    title: str,
    assignees: Optional[List[str]] = None,
    department: Optional[str] = None,
    description: str = "",
    priority: str = "medium",
    due_date: Optional[date] = None,
    confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    payload = {
        "title": (title or "").strip(),
        "assignees": assignees or [],
        "department": (department or "").strip() or None,
        "description": (description or "").strip(),
        "priority": (priority or "medium").strip().lower(),
        "due_date": due_date.isoformat() if due_date else None,
    }
    check = await _consume_confirmation(actor.id, "assign_task", confirmation_id, payload)
    if not check.get("ok"):
        return check
    try:
        res = await task_repo.assign_tasks(
            actor, title=payload["title"], description=payload["description"],
            assignees=payload["assignees"], department=payload["department"],
            priority=payload["priority"], due_date=due_date, via_chatbot=True,
        )
    except (task_repo.TaskError, ValueError) as exc:
        await _finalize_confirmation(check["conf_id"], {"error": str(exc)}, succeeded=False)
        return {"error": str(exc)}
    await _finalize_confirmation(check["conf_id"], res, succeeded=True)
    return res


async def _resolve_task_for_update(
    session,
    actor_row: User,
    *,
    task_id: Optional[int],
    task_query: Optional[str],
    wants_edit: bool,
) -> Dict[str, Any]:
    """Resolve a task by ID, title substring, or ordinal from the actor's authorized tasks."""
    if task_id is not None:
        t = await session.get(Task, int(task_id))
        if not t:
            return {"ok": False, "error": f"Task #{task_id} was not found."}
        is_assignee = t.assigned_to == actor_row.id
        is_owner = t.created_by == actor_row.id or actor_row.role == "hr_admin"
        if not is_owner and actor_row.role == "dept_hr":
            dept_ids, _ = await task_repo._dept_hr_scope(session, actor_row)
            assignee_row = await session.get(User, t.assigned_to)
            is_owner = bool(assignee_row and assignee_row.department_id in dept_ids)
        if not (is_assignee or is_owner):
            return {"ok": False, "unauthorized": True, "error": "You can only update tasks that are assigned to you or that you created."}
        if wants_edit and not is_owner:
            return {"ok": False, "unauthorized": True, "error": "Only the person who assigned the task (or authorized HR) can edit its details. You can change its status."}
        return {"ok": True, "task": t}

    raw_q = (task_query or "").strip()
    if not raw_q:
        return {"ok": False, "error": "Please specify the task ID (e.g. #12) or task title to update."}

    # Gather actor's authorized tasks (assigned to me first, prioritized for completion)
    mine_rows = (
        await session.execute(
            select(Task).where(Task.assigned_to == actor_row.id).order_by(Task.id.asc())
        )
    ).scalars().all()

    low_q = raw_q.lower()
    ordinal_map = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "last": -1}
    for word, idx in ordinal_map.items():
        if re.search(rf"\b{word}\b", low_q):
            open_mine = [t for t in mine_rows if t.status != "done"]
            pool = open_mine or mine_rows
            if not pool:
                return {"ok": False, "error": "You don't have any tasks assigned to you."}
            if idx == -1:
                return {"ok": True, "task": pool[-1]}
            if idx < len(pool):
                return {"ok": True, "task": pool[idx]}
            return {"ok": False, "error": f"You only have {len(pool)} task(s) assigned to you."}

    # Title match within own tasks first
    stop = {"my", "the", "a", "an", "task", "tasks", "as", "status", "to", "done", "completed", "complete", "in", "progress", "todo", "mark", "change", "update", "set"}
    tokens = [w for w in re.findall(r"[a-z0-9]+", low_q) if w not in stop]
    phrase = " ".join(tokens).strip() or low_q

    def _matches(t: Task) -> bool:
        tl = (t.title or "").lower()
        return phrase in tl or (tokens and all(tok in tl for tok in tokens))

    hits = [t for t in mine_rows if _matches(t)]
    if not hits:
        # Check tasks created by actor / within HR scope if not found in mine
        created_rows = (
            await session.execute(
                select(Task).where(Task.created_by == actor_row.id).order_by(Task.id.asc())
            )
        ).scalars().all()
        hits = [t for t in created_rows if _matches(t)]
    if not hits and actor_row.role == "hr_admin":
        all_rows = (await session.execute(select(Task).order_by(Task.id.asc()))).scalars().all()
        hits = [t for t in all_rows if _matches(t)]

    if len(hits) == 1:
        t = hits[0]
        is_assignee = t.assigned_to == actor_row.id
        is_owner = t.created_by == actor_row.id or actor_row.role == "hr_admin"
        if not is_owner and actor_row.role == "dept_hr":
            dept_ids, _ = await task_repo._dept_hr_scope(session, actor_row)
            assignee_row = await session.get(User, t.assigned_to)
            is_owner = bool(assignee_row and assignee_row.department_id in dept_ids)
        if wants_edit and not is_owner:
            return {"ok": False, "unauthorized": True, "error": "Only the person who assigned the task (or authorized HR) can edit its details. You can change its status."}
        return {"ok": True, "task": t}
    if len(hits) > 1:
        opts = "\n".join(
            f"- **#{t.id}** — {t.title} ({t.status.replace('_', ' ')}, due {t.due_date.isoformat() if t.due_date else 'not set'})"
            for t in hits[:8]
        )
        return {
            "ok": False,
            "error": f"Multiple tasks matched '{raw_q}'. Please specify the task ID:\n{opts}",
        }
    return {"ok": False, "error": f"I couldn't find an authorized task matching '{raw_q}'."}


async def prepare_update_task(
    actor_id: str,
    *,
    thread_id: Optional[str],
    task_id: Optional[int],
    task_query: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    due_date: Optional[date] = None,
    reassign_to: Optional[str] = None,
) -> Dict[str, Any]:
    actor = await user_repo.get_user_by_id(actor_id)
    if not actor or not actor.is_active:
        return {"ok": False, "error": "Authenticated user not found or inactive."}
    try:
        norm_st = task_repo.norm_status(status) if status else None
    except task_repo.TaskError as exc:
        return {"ok": False, "error": str(exc)}
    wants_edit = any(v is not None for v in (priority, due_date, reassign_to))
    async with get_session() as session:
        actor_row = await session.get(User, actor.id)
        resolved = await _resolve_task_for_update(
            session, actor_row, task_id=task_id, task_query=task_query, wants_edit=wants_edit
        )
        if not resolved.get("ok"):
            return resolved
        t = resolved["task"]
    payload = {
        "task_id": int(t.id),
        "status": norm_st,
        "priority": (priority or "").strip().lower() or None,
        "due_date": due_date.isoformat() if due_date else None,
        "reassign_to": (reassign_to or "").strip() or None,
    }
    changes = []
    if payload["status"]:
        changes.append(f"- **Status:** {t.status.replace('_', ' ')} → {payload['status'].replace('_', ' ')}")
    if payload["priority"]:
        changes.append(f"- **Priority:** {t.priority} → {payload['priority']}")
    if payload["due_date"]:
        changes.append(f"- **Due date:** {t.due_date.isoformat() if t.due_date else 'None'} → {payload['due_date']}")
    if payload["reassign_to"]:
        changes.append(f"- **Reassign to:** {payload['reassign_to']}")
    if not changes:
        return {"ok": False, "error": "Please specify what to update (status, priority, due date, or assignee)."}

    preview_text = (
        "### Update Task Preview (Confirmation Required)\n"
        f"- **Task:** #{t.id} — {t.title}\n"
        + "\n".join(changes)
        + "\n\nReply **Confirm** to apply this update, or **Cancel** to discard."
    )
    conf = await create_pending_confirmation(
        user_id=actor.id, thread_id=thread_id, action_type="update_task",
        payload=payload, preview_text=preview_text,
    )
    return {"ok": True, "confirmation_id": conf["confirmation_id"], "action_type": "update_task", "preview": payload, "preview_text": preview_text, "expires_at": conf["expires_at"]}


async def update_task_tx(
    actor: User,
    *,
    task_id: int,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    due_date: Optional[date] = None,
    reassign_to: Optional[str] = None,
    confirmation_id: Optional[str] = None,
) -> Dict[str, Any]:
    try:
        norm_st = task_repo.norm_status(status) if status else None
    except task_repo.TaskError as exc:
        return {"error": str(exc)}
    payload = {
        "task_id": int(task_id),
        "status": norm_st,
        "priority": (priority or "").strip().lower() or None,
        "due_date": due_date.isoformat() if due_date else None,
        "reassign_to": (reassign_to or "").strip() or None,
    }
    check = await _consume_confirmation(actor.id, "update_task", confirmation_id, payload)
    if not check.get("ok"):
        return check
    try:
        res = await task_repo.update_task(
            actor, int(task_id), status=payload["status"], priority=payload["priority"],
            due_date=due_date, reassign_to=payload["reassign_to"],
        )
    except (task_repo.TaskError, ValueError) as exc:
        await _finalize_confirmation(check["conf_id"], {"error": str(exc)}, succeeded=False)
        return {"error": str(exc)}
    await _finalize_confirmation(check["conf_id"], res, succeeded=True)
    return res
