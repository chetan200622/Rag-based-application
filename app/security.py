"""Password hashing, JWT issuing and FastAPI auth dependencies.

Only the standard library (hashlib.scrypt) is used for passwords and PyJWT for
tokens, so there are no heavy native dependencies to install on free hosts.
"""
import base64
import hashlib
import hmac
import os
import secrets
import string
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings
from db.models import User
from db.user_repository import get_user_by_id, is_initial_hr_admin

_bearer = HTTPBearer(auto_error=False)

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1
_TEMP_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_TEMP_LOWER = "abcdefghijkmnopqrstuvwxyz"
_TEMP_DIGITS = "23456789"
_TEMP_SYMBOLS = "!@#$%^&*-_"


def generate_temporary_password(length: int = 14) -> str:
    """Generate a unique, high-entropy temporary initial password."""
    n = max(12, int(length))
    required = [
        secrets.choice(_TEMP_UPPER),
        secrets.choice(_TEMP_LOWER),
        secrets.choice(_TEMP_DIGITS),
        secrets.choice(_TEMP_SYMBOLS),
    ]
    pool = _TEMP_UPPER + _TEMP_LOWER + _TEMP_DIGITS + _TEMP_SYMBOLS
    rest = [secrets.choice(pool) for _ in range(n - len(required))]
    chars = required + rest
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32
    )
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(
            password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=len(expected)
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def verify_google_id_token(credential: str) -> Dict:
    """Verify a Google Identity Services ID token server-side.

    Checks signature, issuer, audience (GOOGLE_CLIENT_ID), expiry, email_verified,
    and returns `{sub, email, email_verified}`. Never logs the token.
    """
    client_id = (settings.google_client_id or "").strip()
    if not client_id:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Google Sign-In is not configured on this server.",
        )
    if not credential or not credential.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing Google credential token.")
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token as google_id_token

        info = google_id_token.verify_oauth2_token(
            credential.strip(),
            google_requests.Request(),
            audience=client_id,
        )
    except ValueError:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid or expired Google sign-in token. Please try again.",
        )
    except Exception:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Google authentication is temporarily unavailable. Please use your password or try again.",
        )

    issuer = str(info.get("iss") or "")
    if issuer not in ("accounts.google.com", "https://accounts.google.com"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid Google token issuer.")
    sub = str(info.get("sub") or "").strip()
    email = str(info.get("email") or "").strip().lower()
    if not sub or not email:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Google token is missing required account identity.")
    if info.get("email_verified") is not True:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your Google account email must be verified.")
    return {"sub": sub, "email": email, "email_verified": True, "nonce": info.get("nonce")}


def create_access_token(user: User, *, scope: str = "workspace", expires_minutes: Optional[int] = None) -> str:
    now = datetime.now(timezone.utc)
    delta = (
        timedelta(minutes=expires_minutes)
        if expires_minutes is not None
        else timedelta(hours=settings.access_token_hours)
    )
    payload: Dict = {
        "sub": user.id,
        "role": user.role,
        "scope": scope,
        "tv": int(getattr(user, "token_version", 1) or 1),
        "iat": now,
        "exp": now + delta,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


_LINK_TOKEN_TTL_MINUTES = 10
# Single-use link authorization JTIs bound to (user_id, token_version, nonce, exp).
_ACTIVE_LINK_JTIS: Dict[str, Dict] = {}


def _prune_expired_link_jtis() -> None:
    now_ts = datetime.now(timezone.utc).timestamp()
    expired = [k for k, v in _ACTIVE_LINK_JTIS.items() if v["exp"] < now_ts]
    for k in expired:
        _ACTIVE_LINK_JTIS.pop(k, None)


def create_google_link_token(user: User) -> Dict[str, str]:
    """Create a short-lived (10 min), single-use linking token + nonce bound to `user`."""
    _prune_expired_link_jtis()
    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=_LINK_TOKEN_TTL_MINUTES)
    jti = secrets.token_urlsafe(18)
    nonce = secrets.token_urlsafe(18)
    tv = int(getattr(user, "token_version", 1) or 1)
    payload: Dict = {
        "sub": user.id,
        "role": user.role,
        "scope": "google_link",
        "tv": tv,
        "jti": jti,
        "nonce": nonce,
        "iat": now,
        "exp": exp,
    }
    _ACTIVE_LINK_JTIS[jti] = {"user_id": user.id, "tv": tv, "nonce": nonce, "exp": exp.timestamp()}
    token = jwt.encode(payload, settings.jwt_secret, algorithm="HS256")
    return {"link_token": token, "nonce": nonce, "expires_in_seconds": _LINK_TOKEN_TTL_MINUTES * 60}


def verify_and_consume_google_link_token(link_token: str, user: User) -> str:
    """Validate and atomically consume a single-use Google linking token. Returns its bound nonce."""
    _prune_expired_link_jtis()
    try:
        payload = decode_token_payload(link_token)
    except jwt.PyJWTError:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Your Google linking session has expired. Please verify your password again.",
        )
    if payload.get("scope") != "google_link":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid linking authorization token.")
    if payload.get("sub") != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Linking authorization does not belong to this account.")
    tv = int(payload.get("tv", 0) or 0)
    user_tv = int(getattr(user, "token_version", 1) or 1)
    if tv != user_tv:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session invalidated. Please verify your password again.")
    jti = str(payload.get("jti") or "")
    entry = _ACTIVE_LINK_JTIS.pop(jti, None)
    if not entry or entry.get("user_id") != user.id or entry.get("tv") != user_tv:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "This linking authorization has already been used or expired. Please verify your password again.",
        )
    return str(entry.get("nonce") or "")


def create_activation_token(user: User) -> str:
    """Short-lived (15 min) restricted token issued only for first-login activation."""
    return create_access_token(user, scope="activate", expires_minutes=15)


def decode_token_payload(token: str) -> Dict:
    return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])


def decode_token(token: str) -> str:
    return decode_token_payload(token)["sub"]


async def _authenticate_user(
    creds: Optional[HTTPAuthorizationCredentials],
    *,
    allow_activation_scope: bool = False,
) -> User:
    if creds is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    try:
        payload = decode_token_payload(creds.credentials)
        user_id = payload["sub"]
    except (jwt.PyJWTError, KeyError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    user = await get_user_by_id(user_id)
    if user is None or not user.is_active or user.employment_status == "inactive":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User not found or disabled")
    token_ver = int(payload.get("tv", 1) or 1)
    user_ver = int(getattr(user, "token_version", 1) or 1)
    if token_ver != user_ver:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session invalidated. Please sign in again.")
    if not allow_activation_scope and payload.get("scope") in ("activate", "google_link"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Please complete account activation before accessing the workspace.",
            headers={"X-Password-Change-Required": "true"},
        )
    return user


async def get_authenticated_user_allow_password_change(
    creds: HTTPAuthorizationCredentials = Depends(_bearer),
) -> User:
    """Authenticate active users, including accounts flagged for mandatory password change/activation."""
    return await _authenticate_user(creds, allow_activation_scope=True)


async def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(_bearer),
) -> User:
    user = await _authenticate_user(creds)
    if getattr(user, "must_change_password", False):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "You must change your temporary password before accessing the workspace.",
            headers={"X-Password-Change-Required": "true"},
        )
    return user


def require_roles(*roles: str) -> Callable:
    async def dep(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have permission to do that")
        return user

    return dep


def user_public(user: User, *, assigned_departments: Optional[List[Dict]] = None) -> Dict:
    out = {
        "id": user.id,
        "employee_id": user.employee_id,
        "name": user.name,
        "email": user.email,
        "role": user.role,
        "department_id": getattr(user, "department_id", None),
        "department": user.department,
        "job_title": user.job_title,
        "manager_id": user.manager_id,
        "office": user.office,
        "employment_type": user.employment_type,
        "employment_status": user.employment_status,
        "probation_status": user.probation_status,
        "joining_date": user.joining_date.isoformat() if user.joining_date else None,
        "remote_compatible": user.remote_compatible,
        "is_active": user.is_active,
        "must_change_password": bool(getattr(user, "must_change_password", False)),
        "password_changed_at": (
            user.password_changed_at.isoformat() if getattr(user, "password_changed_at", None) else None
        ),
        "password_enabled": str(getattr(user, "password_hash", "") or "").startswith("scrypt$"),
        "google_linked": bool(getattr(user, "google_sub", None)),
        "google_linked_at": (
            user.google_linked_at.isoformat() if getattr(user, "google_linked_at", None) else None
        ),
        "is_initial_hr_admin": is_initial_hr_admin(user),
    }
    if assigned_departments is not None:
        out["assigned_departments"] = assigned_departments
    return out
