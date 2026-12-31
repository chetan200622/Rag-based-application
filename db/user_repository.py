"""User CRUD + the fuzzy "who did they mean?" lookup the chatbot relies on."""
import difflib
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from db.models import (
    AuditLog,
    Department,
    EMPLOYMENT_STATUSES,
    EMPLOYMENT_TYPES,
    PROBATION_STATUSES,
    ROLES,
    User,
)
from db.session import get_session

_AUDIT_TRACKED_FIELDS = (
    "name",
    "role",
    "department_id",
    "department",
    "job_title",
    "manager_id",
    "office",
    "employment_type",
    "employment_status",
    "probation_status",
    "joining_date",
    "remote_compatible",
    "is_active",
    "must_change_password",
)


def is_initial_hr_admin(user: Optional[User]) -> bool:
    """Return True if `user` is the configured initial HR Admin (`hr_admin`)."""
    if user is None or user.role != "hr_admin":
        return False
    configured = (get_settings().admin_email or "").strip().lower()
    if configured:
        return (user.email or "").strip().lower() == configured
    return True


def _is_initial_admin_email(email: Optional[str]) -> bool:
    configured = (get_settings().admin_email or "").strip().lower()
    return bool(configured and (email or "").strip().lower() == configured)


def _audit_val(val: Any) -> Any:
    if isinstance(val, (date, datetime)):
        return val.isoformat()
    return val


async def get_user_by_id(user_id: str) -> Optional[User]:
    async with get_session() as session:
        return await session.get(User, user_id)


async def get_user_by_employee_id(employee_id: str) -> Optional[User]:
    async with get_session() as session:
        res = await session.execute(select(User).where(User.employee_id == employee_id.strip()))
        return res.scalar_one_or_none()


async def get_user_by_email(email: str) -> Optional[User]:
    async with get_session() as session:
        res = await session.execute(select(User).where(func.lower(User.email) == email.strip().lower()))
        return res.scalar_one_or_none()


async def get_user_by_google_sub(google_sub: str) -> Optional[User]:
    if not google_sub or not google_sub.strip():
        return None
    async with get_session() as session:
        res = await session.execute(select(User).where(User.google_sub == google_sub.strip()))
        return res.scalar_one_or_none()


async def list_users(include_inactive: bool = False) -> List[User]:
    async with get_session() as session:
        stmt = select(User).order_by(User.employee_id)
        if not include_inactive:
            stmt = stmt.where(User.is_active.is_(True))
        return list((await session.execute(stmt)).scalars().all())


async def _next_employee_id(session: AsyncSession) -> str:
    res = await session.execute(select(User.employee_id))
    highest = 0
    for (eid,) in res.all():
        digits = "".join(ch for ch in eid if ch.isdigit())
        if digits:
            highest = max(highest, int(digits))
    return f"E{highest + 1:03d}"


def derive_probation_status(employment_type: str, employment_status: str) -> str:
    if employment_type == "intern" or employment_status == "not_applicable":
        return "not_applicable"
    if employment_status == "confirmed":
        return "completed"
    if employment_status == "probation":
        return "on_probation"
    return "pending"


async def create_user(
    *,
    name: str,
    email: str,
    password_hash: str,
    role: str = "employee",
    department_id: Optional[str] = None,
    department: str = "General",
    job_title: str = "",
    employee_id: Optional[str] = None,
    manager_id: Optional[str] = None,
    office: str = "",
    employment_type: str = "permanent",
    employment_status: str = "pending_onboarding",
    probation_status: Optional[str] = None,
    joining_date: Optional[date] = None,
    remote_compatible: bool = True,
    is_active: bool = True,
    must_change_password: bool = False,
    password_changed_at: Optional[datetime] = None,
    actor_user_id: Optional[str] = None,
) -> User:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    if employment_type not in EMPLOYMENT_TYPES:
        raise ValueError(f"employment_type must be one of {EMPLOYMENT_TYPES}")
    if employment_status not in EMPLOYMENT_STATUSES:
        raise ValueError(f"employment_status must be one of {EMPLOYMENT_STATUSES}")
    resolved_probation = probation_status or derive_probation_status(employment_type, employment_status)
    if resolved_probation not in PROBATION_STATUSES:
        raise ValueError(f"probation_status must be one of {PROBATION_STATUSES}")

    async with get_session() as session:
        dup = await session.execute(select(User.id).where(func.lower(User.email) == email.strip().lower()))
        if dup.scalar_one_or_none():
            raise ValueError("A user with this email already exists")

        eid = employee_id.strip() if employee_id else await _next_employee_id(session)
        dup_eid = await session.execute(select(User.id).where(User.employee_id == eid))
        if dup_eid.scalar_one_or_none():
            raise ValueError(f"A user with employee_id '{eid}' already exists")

        dept_id_clean = department_id.strip() if department_id else None
        dept_name_clean = department.strip() or "General"
        if dept_id_clean:
            dept_row = await session.get(Department, dept_id_clean)
            if not dept_row or not dept_row.is_active:
                raise ValueError("Department not found or inactive.")
            dept_name_clean = dept_row.name

        mgr_eid = manager_id.strip() if manager_id else None
        if mgr_eid:
            if role in ("hr_admin", "dept_hr", "manager"):
                raise ValueError(f"Users with role '{role}' cannot be assigned a reporting manager.")
            if mgr_eid == eid:
                raise ValueError("An employee cannot be their own manager")
            mgr = (
                await session.execute(select(User).where(User.employee_id == mgr_eid))
            ).scalar_one_or_none()
            if not mgr or not mgr.is_active:
                raise ValueError(f"Manager '{mgr_eid}' not found or inactive")
            if mgr.role != "manager":
                raise ValueError(
                    "Reporting manager must hold the 'manager' role; HR Admin and Department HR cannot be assigned as reporting managers."
                )
            if dept_id_clean and mgr.department_id != dept_id_clean:
                raise ValueError("Reporting manager must belong to the same department as the employee.")

        effective_active = False if employment_status == "inactive" else bool(is_active)
        user = User(
            employee_id=eid,
            name=name.strip(),
            email=email.strip().lower(),
            password_hash=password_hash,
            role=role,
            department_id=dept_id_clean,
            department=dept_name_clean,
            job_title=job_title.strip(),
            manager_id=mgr_eid,
            office=(office or "").strip(),
            employment_type=employment_type,
            employment_status=employment_status,
            probation_status=resolved_probation,
            joining_date=joining_date,
            remote_compatible=bool(remote_compatible),
            is_active=effective_active,
            must_change_password=bool(must_change_password),
            password_changed_at=password_changed_at,
            token_version=1,
        )
        session.add(user)
        await session.flush()
        if actor_user_id:
            changes = {
                f: {"before": None, "after": _audit_val(getattr(user, f))}
                for f in _AUDIT_TRACKED_FIELDS
                if getattr(user, f) is not None
            }
            session.add(
                AuditLog(
                    actor_user_id=actor_user_id,
                    target_user_id=user.id,
                    target_department_id=dept_id_clean,
                    entity_type="user",
                    entity_id=user.id,
                    action="user_created",
                    changes=changes,
                )
            )
            await session.flush()
        return user


async def update_user(
    user_id: str,
    actor_user_id: Optional[str] = None,
    allow_structural_change: bool = False,
    **fields: Any,
) -> Optional[User]:
    allowed = {
        "name",
        "role",
        "department_id",
        "department",
        "job_title",
        "is_active",
        "password_hash",
        "manager_id",
        "office",
        "employment_type",
        "employment_status",
        "probation_status",
        "joining_date",
        "remote_compatible",
        "must_change_password",
        "password_changed_at",
        "token_version",
    }
    structural_fields = {"role", "department_id", "department", "manager_id"}
    nullable_fields = {"manager_id", "joining_date", "department_id", "password_changed_at"}
    async with get_session() as session:
        # Peek without locking first; if HR Admin status may change, lock active hr_admin rows
        # in deterministic ID order BEFORE locking target row to avoid AB/BA deadlocks.
        peek = (
            await session.execute(select(User.role, User.is_active).where(User.id == user_id))
        ).first()
        if not peek:
            return None
        if peek[0] == "hr_admin":
            await session.execute(
                select(User.id)
                .where(User.role == "hr_admin", User.is_active.is_(True))
                .order_by(User.id)
                .with_for_update()
            )

        res = await session.execute(
            select(User).where(User.id == user_id).with_for_update()
        )
        user = res.scalar_one_or_none()
        if not user:
            return None

        cleaned: Dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if value is None and key not in nullable_fields:
                continue
            if key in structural_fields and not allow_structural_change and user.employment_status != "pending_onboarding":
                current_val = getattr(user, key)
                if value != current_val:
                    raise ValueError(
                        "Organizational assignments (role, department, reporting manager) are fixed after creation."
                    )
                continue
            if key == "role" and value not in ROLES:
                raise ValueError(f"role must be one of {ROLES}")
            if key == "employment_type" and value not in EMPLOYMENT_TYPES:
                raise ValueError(f"employment_type must be one of {EMPLOYMENT_TYPES}")
            if key == "employment_status" and value not in EMPLOYMENT_STATUSES:
                raise ValueError(f"employment_status must be one of {EMPLOYMENT_STATUSES}")
            if key == "probation_status" and value not in PROBATION_STATUSES:
                raise ValueError(f"probation_status must be one of {PROBATION_STATUSES}")
            if key == "department_id":
                if value:
                    d_row = await session.get(Department, str(value).strip())
                    if not d_row or not d_row.is_active:
                        raise ValueError("Department not found or inactive.")
                    cleaned["department"] = d_row.name
                    value = d_row.id
                else:
                    value = None
            if key == "manager_id":
                if value:
                    mgr_eid = str(value).strip()
                    if mgr_eid == user.employee_id:
                        raise ValueError("An employee cannot be their own manager")
                    mgr = (
                        await session.execute(
                            select(User).where(User.employee_id == mgr_eid)
                        )
                    ).scalar_one_or_none()
                    if not mgr or not mgr.is_active:
                        raise ValueError(f"Manager '{mgr_eid}' not found or inactive")
                    if mgr.role != "manager":
                        raise ValueError("Reporting manager must hold the 'manager' role.")
                    target_dept_id = cleaned.get("department_id", user.department_id)
                    if target_dept_id and mgr.department_id != target_dept_id:
                        raise ValueError("Reporting manager must belong to the same department.")
                    value = mgr_eid
                else:
                    value = None
            cleaned[key] = value

        # Synchronize employment_status="inactive" with is_active=False
        resulting_status = cleaned.get("employment_status", user.employment_status)
        if cleaned.get("employment_status") == "inactive":
            cleaned["is_active"] = False
        elif cleaned.get("is_active") is True and resulting_status == "inactive":
            raise ValueError(
                "Change employment_status from 'inactive' before reactivating the account."
            )

        new_role = cleaned.get("role", user.role)
        new_active = cleaned.get("is_active", user.is_active)

        # Protect the initial HR Admin identified by ADMIN_EMAIL
        if _is_initial_admin_email(user.email) and (new_role != "hr_admin" or not new_active):
            raise ValueError("The initial HR Admin account cannot be demoted or deactivated.")

        # Transaction-safe last-active-HR-Admin protection
        if user.role == "hr_admin" and user.is_active and (new_role != "hr_admin" or not new_active):
            hr_ids = (
                await session.execute(
                    select(User.id)
                    .where(User.role == "hr_admin", User.is_active.is_(True))
                    .order_by(User.id)
                    .with_for_update()
                )
            ).scalars().all()
            if not [uid for uid in hr_ids if uid != user.id]:
                raise ValueError("Cannot demote or deactivate the last active HR Admin.")

        before_vals = {f: getattr(user, f) for f in _AUDIT_TRACKED_FIELDS}
        for key, value in cleaned.items():
            setattr(user, key, value)

        if actor_user_id:
            changes: Dict[str, Dict[str, Any]] = {}
            for f in _AUDIT_TRACKED_FIELDS:
                old_v = before_vals[f]
                new_v = getattr(user, f)
                if old_v != new_v:
                    changes[f] = {"before": _audit_val(old_v), "after": _audit_val(new_v)}
            if changes:
                session.add(
                    AuditLog(
                        actor_user_id=actor_user_id,
                        target_user_id=user.id,
                        target_department_id=user.department_id,
                        entity_type="user",
                        entity_id=user.id,
                        action="user_updated",
                        changes=changes,
                    )
                )
        await session.flush()
        return user


async def link_google_for_existing_user(
    user_id: str,
    *,
    google_sub: str,
    google_email: str,
) -> User:
    """Atomically link a verified Google account to an existing activated password user.

    Preserves permanent password_hash, role, department, employee_id, manager_id, and leave balances.
    Does not allow unauthorized replacement of an already-linked Google identity.
    """
    sub_clean = (google_sub or "").strip()
    gemail = (google_email or "").strip().lower()
    if not sub_clean or not gemail:
        raise ValueError("Invalid Google identity.")

    async with get_session() as session:
        user = (
            await session.execute(select(User).where(User.id == user_id).with_for_update())
        ).scalar_one_or_none()
        if not user or not user.is_active or user.employment_status == "inactive":
            raise PermissionError("Account not found or inactive.")
        if bool(user.must_change_password):
            raise ValueError("Complete first-login activation before linking from your profile.")
        if user.google_sub:
            raise FileExistsError("A Google account is already linked to this IntelliHR account.")
        if (user.email or "").strip().lower() != gemail:
            raise PermissionError(
                f"The selected Google account ({gemail}) does not match your registered IntelliHR email ({user.email})."
            )

        existing = (
            await session.execute(select(User.id).where(User.google_sub == sub_clean))
        ).scalar_one_or_none()
        if existing and existing != user.id:
            raise FileExistsError("This Google account is already linked to another IntelliHR account.")

        user.google_sub = sub_clean
        user.google_linked_at = datetime.now(timezone.utc)

        session.add(
            AuditLog(
                actor_user_id=user.id,
                target_user_id=user.id,
                target_department_id=user.department_id,
                entity_type="user",
                entity_id=user.id,
                action="google_account_linked",
                changes={
                    "google_linked": {"before": False, "after": True},
                    "password_preserved": {"before": True, "after": True},
                },
            )
        )
        await session.flush()
        return user


async def link_google_and_activate(
    user_id: str,
    *,
    google_sub: str,
    google_email: str,
) -> User:
    """Atomically link a verified Google identity, clear must_change_password, invalidate temp password & sessions."""
    import secrets

    sub_clean = (google_sub or "").strip()
    gemail = (google_email or "").strip().lower()
    if not sub_clean or not gemail:
        raise ValueError("Invalid Google identity.")

    async with get_session() as session:
        user = (
            await session.execute(select(User).where(User.id == user_id).with_for_update())
        ).scalar_one_or_none()
        if not user or not user.is_active or user.employment_status == "inactive":
            raise PermissionError("Account not found or inactive.")
        if not bool(user.must_change_password):
            raise ValueError("Account is already activated.")
        if (user.email or "").strip().lower() != gemail:
            raise PermissionError(
                f"The selected Google account ({gemail}) does not match your registered IntelliHR email ({user.email})."
            )

        existing = (
            await session.execute(select(User.id).where(User.google_sub == sub_clean))
        ).scalar_one_or_none()
        if existing and existing != user.id:
            raise FileExistsError("This Google account is already linked to another IntelliHR account.")

        now = datetime.now(timezone.utc)
        old_tv = int(user.token_version or 1)
        user.google_sub = sub_clean
        user.google_linked_at = now
        user.must_change_password = False
        user.password_changed_at = now
        # Permanently invalidate the temporary password (verify_password rejects non-scrypt hashes).
        user.password_hash = "google-only$" + secrets.token_hex(16)
        user.token_version = old_tv + 1

        session.add(
            AuditLog(
                actor_user_id=user.id,
                target_user_id=user.id,
                target_department_id=user.department_id,
                entity_type="user",
                entity_id=user.id,
                action="account_activated_google",
                changes={
                    "google_linked": {"before": False, "after": True},
                    "must_change_password": {"before": True, "after": False},
                    "temp_password_invalidated": {"before": False, "after": True},
                    "token_version_rotated": {"before": old_tv, "after": user.token_version},
                },
            )
        )
        await session.flush()
        return user


async def change_own_password(
    user_id: str,
    *,
    current_password: str,
    new_password: str,
    verify_fn: Callable[[str, str], bool],
    hash_fn: Callable[[str], str],
) -> User:
    """Verify current/temporary password, set new password, clear mandatory flag, and rotate sessions."""
    if len(new_password or "") < 8:
        raise ValueError("New password must be at least 8 characters long.")
    if current_password == new_password:
        raise ValueError("New password must differ from your current temporary password.")

    async with get_session() as session:
        user = (
            await session.execute(select(User).where(User.id == user_id).with_for_update())
        ).scalar_one_or_none()
        if not user or not user.is_active or user.employment_status == "inactive":
            raise ValueError("Account not found or inactive.")
        if not verify_fn(current_password, user.password_hash):
            raise ValueError("Current password is incorrect.")

        was_mandatory = bool(user.must_change_password)
        user.password_hash = hash_fn(new_password)
        user.must_change_password = False
        user.password_changed_at = datetime.now(timezone.utc)
        user.token_version = int(user.token_version or 1) + 1

        session.add(
            AuditLog(
                actor_user_id=user.id,
                target_user_id=user.id,
                target_department_id=user.department_id,
                entity_type="user",
                entity_id=user.id,
                action="password_changed",
                changes={
                    "must_change_password": {"before": was_mandatory, "after": False},
                    "token_version_rotated": {"before": user.token_version - 1, "after": user.token_version},
                },
            )
        )
        await session.flush()
        return user


async def reset_user_password(
    actor: User,
    target_user_id: str,
    *,
    temp_password: str,
    hash_fn: Callable[[str], str],
    assigned_dept_ids: Optional[Set[str]] = None,
) -> User:
    """Authorized admin password reset: sets new temporary password, forces change, rotates sessions."""
    if actor.role not in ("hr_admin", "dept_hr"):
        raise PermissionError("Unauthorized: only HR Admin or assigned Department HR can reset passwords.")

    async with get_session() as session:
        target = (
            await session.execute(select(User).where(User.id == target_user_id).with_for_update())
        ).scalar_one_or_none()
        if not target:
            raise LookupError("User not found.")
        if target.id == actor.id:
            raise ValueError("Use Change Password to update your own password.")
        if target.role == "hr_admin" or _is_initial_admin_email(target.email):
            raise PermissionError("Unauthorized: HR Admin password cannot be reset by another user.")

        if actor.role == "dept_hr":
            if target.role not in ("manager", "employee"):
                raise PermissionError(
                    "Unauthorized: Department HR can only reset passwords for managers and employees."
                )
            allowed_depts = assigned_dept_ids if assigned_dept_ids is not None else set(
                (
                    await session.execute(
                        select(Department.id).where(
                            Department.hr_user_id == actor.id,
                            Department.is_active.is_(True),
                        )
                    )
                ).scalars().all()
            )
            if not target.department_id or target.department_id not in allowed_depts:
                raise PermissionError(
                    "Unauthorized: Department HR can only reset passwords within assigned departments."
                )

        if not target.is_active or target.employment_status == "inactive":
            raise ValueError("Cannot reset password for an inactive or suspended account.")

        before_must = bool(target.must_change_password)
        was_google_linked = bool(target.google_sub)
        target.password_hash = hash_fn(temp_password)
        target.must_change_password = True
        # Revoke any previously linked Google identity during HR-assisted account recovery.
        target.google_sub = None
        target.google_linked_at = None
        target.token_version = int(target.token_version or 1) + 1

        session.add(
            AuditLog(
                actor_user_id=actor.id,
                target_user_id=target.id,
                target_department_id=target.department_id,
                entity_type="user",
                entity_id=target.id,
                action="password_reset",
                changes={
                    "must_change_password": {"before": before_must, "after": True},
                    "google_link_revoked": {"before": was_google_linked, "after": False},
                    "token_version_rotated": {"before": target.token_version - 1, "after": target.token_version},
                },
            )
        )
        await session.flush()
        return target


async def count_users() -> int:
    async with get_session() as session:
        return (await session.execute(select(func.count()).select_from(User))).scalar_one()


async def list_departments() -> List[str]:
    async with get_session() as session:
        res = await session.execute(
            select(User.department).where(User.is_active.is_(True)).distinct().order_by(User.department)
        )
        return [d for (d,) in res.all() if d]


# --------------------------------------------------------------------------
# Resolving a free-text reference to a user. Used by the chatbot tools so HR
# can say "assign this to Priya" or "to E003" or "to priya@company.com".
# --------------------------------------------------------------------------

_ME_WORDS = {"me", "myself", "self", "i", "my"}


async def resolve_user(
    session: AsyncSession, ref: str, actor: Optional[User] = None
) -> Tuple[Optional[User], List[User]]:
    """Returns (match, candidates). `match` is set only when exactly one user
    is a confident hit; otherwise `candidates` holds the ambiguous/near
    matches so the caller can ask the person which one they meant."""
    ref = (ref or "").strip()
    if not ref:
        return None, []
    if actor is not None and ref.lower() in _ME_WORDS:
        return actor, []

    active = (await session.execute(select(User).where(User.is_active.is_(True)))).scalars().all()
    low = ref.lower().lstrip("@")

    exact = [u for u in active if low in (u.employee_id.lower(), u.email.lower(), u.name.lower())]
    if len(exact) == 1:
        return exact[0], []

    # whole-word / prefix matches on name parts ("priya" -> "Priya Sharma")
    tokens = low.split()
    partial = [
        u
        for u in active
        if all(any(part.startswith(t) for part in u.name.lower().split()) for t in tokens)
    ]
    if len(partial) == 1:
        return partial[0], []
    if len(partial) > 1:
        return None, partial

    # typo tolerance: take the best fuzzy match only if it clearly beats the runner-up,
    # otherwise return the near matches so the caller asks instead of guessing.
    scored = sorted(
        ((difflib.SequenceMatcher(None, low, u.name.lower()).ratio(), u) for u in active),
        key=lambda pair: pair[0],
        reverse=True,
    )
    scored = [(r, u) for r, u in scored if r >= 0.75]
    if len(scored) == 1 or (len(scored) > 1 and scored[0][0] - scored[1][0] >= 0.06):
        return scored[0][1], []
    return None, [u for _, u in scored[:3]]


async def resolve_group(session: AsyncSession, department: str) -> List[User]:
    """'everyone' / 'all' -> every active user; otherwise a department."""
    q = select(User).where(User.is_active.is_(True))
    if department.strip().lower() not in ("all", "everyone", "everybody", "company", "*"):
        q = q.where(func.lower(User.department) == department.strip().lower())
    return list((await session.execute(q.order_by(User.employee_id))).scalars().all())


def user_brief(u: User) -> Dict[str, Any]:
    return {
        "id": u.id,
        "employee_id": u.employee_id,
        "name": u.name,
        "department": u.department,
        "role": u.role,
    }
