"""User CRUD + the fuzzy "who did they mean?" lookup the chatbot relies on."""
import difflib
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import (
    EMPLOYMENT_STATUSES,
    EMPLOYMENT_TYPES,
    PROBATION_STATUSES,
    ROLES,
    User,
)
from db.session import get_session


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

        mgr_eid = manager_id.strip() if manager_id else None
        if mgr_eid:
            if mgr_eid == eid:
                raise ValueError("An employee cannot be their own manager")
            mgr = (await session.execute(select(User.id).where(User.employee_id == mgr_eid))).scalar_one_or_none()
            if not mgr:
                raise ValueError(f"Manager '{mgr_eid}' not found")

        user = User(
            employee_id=eid,
            name=name.strip(),
            email=email.strip().lower(),
            password_hash=password_hash,
            role=role,
            department=department.strip() or "General",
            job_title=job_title.strip(),
            manager_id=mgr_eid,
            office=(office or "").strip(),
            employment_type=employment_type,
            employment_status=employment_status,
            probation_status=resolved_probation,
            joining_date=joining_date,
            remote_compatible=bool(remote_compatible),
        )
        session.add(user)
        await session.flush()
        return user


async def update_user(user_id: str, **fields: Any) -> Optional[User]:
    allowed = {
        "name",
        "role",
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
    }
    nullable_fields = {"manager_id", "joining_date"}
    async with get_session() as session:
        user = await session.get(User, user_id)
        if not user:
            return None
        for key, value in fields.items():
            if key not in allowed:
                continue
            if value is None and key not in nullable_fields:
                continue
            if key == "role" and value not in ROLES:
                raise ValueError(f"role must be one of {ROLES}")
            if key == "employment_type" and value not in EMPLOYMENT_TYPES:
                raise ValueError(f"employment_type must be one of {EMPLOYMENT_TYPES}")
            if key == "employment_status" and value not in EMPLOYMENT_STATUSES:
                raise ValueError(f"employment_status must be one of {EMPLOYMENT_STATUSES}")
            if key == "probation_status" and value not in PROBATION_STATUSES:
                raise ValueError(f"probation_status must be one of {PROBATION_STATUSES}")
            if key == "manager_id":
                if value:
                    mgr_eid = str(value).strip()
                    if mgr_eid == user.employee_id:
                        raise ValueError("An employee cannot be their own manager")
                    mgr = (await session.execute(select(User.id).where(User.employee_id == mgr_eid))).scalar_one_or_none()
                    if not mgr:
                        raise ValueError(f"Manager '{mgr_eid}' not found")
                    value = mgr_eid
                else:
                    value = None
            setattr(user, key, value)
        await session.flush()
        return user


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
