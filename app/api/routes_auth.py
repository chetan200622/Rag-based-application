"""Login, mandatory password-change, and current-user identity."""
from fastapi import APIRouter, Depends, HTTPException

from app.api.schemas import (
    ChangePasswordRequest,
    GoogleCredentialRequest,
    GoogleLinkConfirmRequest,
    GoogleLinkPrepareRequest,
    LoginRequest,
    RegisterRequest,
)
from app.config import settings
from app.security import (
    create_access_token,
    create_activation_token,
    create_google_link_token,
    get_authenticated_user_allow_password_change,
    get_current_user,
    hash_password,
    user_public,
    verify_and_consume_google_link_token,
    verify_google_id_token,
    verify_password,
)
from db.department_repository import get_assigned_departments_map, list_departments_scoped
from db.models import User
from db.session import get_session
from db.user_repository import (
    change_own_password,
    get_user_by_email,
    get_user_by_google_sub,
    link_google_and_activate,
    link_google_for_existing_user,
)

router = APIRouter(prefix="/auth", tags=["auth"])


async def _user_payload(user: User) -> dict:
    assigned = None
    if user.role == "dept_hr":
        async with get_session() as session:
            dmap = await get_assigned_departments_map(session, {user.id})
            assigned = dmap.get(user.id, [])
    return user_public(user, assigned_departments=assigned)


@router.post("/login")
async def login(payload: LoginRequest) -> dict:
    user = await get_user_by_email(payload.email)
    if (
        not user
        or not user.is_active
        or user.employment_status == "inactive"
        or not verify_password(payload.password, user.password_hash)
    ):
        raise HTTPException(401, "Incorrect email or password")
    must_change = bool(getattr(user, "must_change_password", False))
    tok = create_activation_token(user) if must_change else create_access_token(user)
    return {
        "token": tok,
        "user": await _user_payload(user),
        "must_change_password": must_change,
    }


@router.post("/google/login")
async def google_login(payload: GoogleCredentialRequest) -> dict:
    """Subsequent login for previously Google-linked users only (no auto-create or auto-link)."""
    info = verify_google_id_token(payload.credential)
    user = await get_user_by_google_sub(info["sub"])
    if not user:
        existing_email = await get_user_by_email(info["email"])
        if existing_email:
            raise HTTPException(
                403,
                "Google account not linked. If you already have an IntelliHR account, sign in with your email and password first, then link your Google account from your profile. If this is your first login, use your temporary credentials to activate your account.",
            )
        raise HTTPException(
            403,
            "No IntelliHR account is registered for this Google account. Contact your HR administrator.",
        )
    if not user.is_active or user.employment_status == "inactive":
        raise HTTPException(403, "Your IntelliHR account is inactive. Contact your HR administrator.")
    if getattr(user, "must_change_password", False):
        raise HTTPException(
            403,
            "Please sign in with your email and temporary password to complete account activation.",
        )
    return {
        "token": create_access_token(user),
        "user": await _user_payload(user),
        "must_change_password": False,
    }


@router.post("/google/link/prepare")
async def google_link_prepare(
    payload: GoogleLinkPrepareRequest,
    user: User = Depends(get_current_user),
) -> dict:
    """Re-verify current IntelliHR password and issue a single-use, 10-min linking authorization + nonce."""
    if not (settings.google_client_id or "").strip():
        raise HTTPException(503, "Google Sign-In is not configured on this server.")
    if getattr(user, "google_sub", None):
        raise HTTPException(409, "A Google account is already linked to this IntelliHR account.")
    if not str(getattr(user, "password_hash", "") or "").startswith("scrypt$"):
        raise HTTPException(400, "Password verification is not available for this account.")
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(401, "Current password is incorrect.")
    return create_google_link_token(user)


@router.post("/google/link")
async def google_link(
    payload: GoogleLinkConfirmRequest,
    user: User = Depends(get_current_user),
) -> dict:
    """Link a verified Google account to an existing activated password user (preserves permanent password)."""
    if getattr(user, "google_sub", None):
        raise HTTPException(409, "A Google account is already linked to this IntelliHR account.")
    # Validate and consume single-use linking token + nonce before mutating DB.
    expected_nonce = verify_and_consume_google_link_token(payload.link_token, user)
    info = verify_google_id_token(payload.credential)
    token_nonce = info.get("nonce")
    if token_nonce is not None and str(token_nonce) != expected_nonce:
        raise HTTPException(401, "Google sign-in nonce mismatch. Please try linking again.")
    try:
        updated = await link_google_for_existing_user(
            user.id,
            google_sub=info["sub"],
            google_email=info["email"],
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    except FileExistsError as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "user": await _user_payload(updated),
        "google_linked": True,
    }


@router.post("/google/activate")
async def google_activate(
    payload: GoogleCredentialRequest,
    user: User = Depends(get_authenticated_user_allow_password_change),
) -> dict:
    """First-login activation: link matching verified Google account, invalidate temp password, issue fresh token."""
    if not getattr(user, "must_change_password", False):
        raise HTTPException(400, "This account is already activated.")
    info = verify_google_id_token(payload.credential)
    try:
        updated = await link_google_and_activate(
            user.id,
            google_sub=info["sub"],
            google_email=info["email"],
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    except FileExistsError as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "token": create_access_token(updated),
        "user": await _user_payload(updated),
        "must_change_password": False,
    }


@router.post("/register")
async def register(_: RegisterRequest) -> dict:
    raise HTTPException(
        403,
        "Public self-registration is disabled. Accounts must be created by an authorized administrator.",
    )


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    user: User = Depends(get_authenticated_user_allow_password_change),
) -> dict:
    try:
        updated = await change_own_password(
            user.id,
            current_password=payload.current_password,
            new_password=payload.new_password,
            verify_fn=verify_password,
            hash_fn=hash_password,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "token": create_access_token(updated),
        "user": await _user_payload(updated),
        "must_change_password": False,
    }


@router.get("/me")
async def me(
    user: User = Depends(get_authenticated_user_allow_password_change),
) -> dict:
    depts = []
    if not getattr(user, "must_change_password", False):
        depts = [d["name"] for d in await list_departments_scoped(user)]
    return {"user": await _user_payload(user), "departments": depts}


@router.get("/config")
async def public_config() -> dict:
    """Public auth capability flags (public signup disabled; exposes only public Google Client ID)."""
    return {
        "allow_signup": bool(settings.allow_signup),
        "google_client_id": (settings.google_client_id or "").strip(),
    }
