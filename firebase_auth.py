"""
OmniCore — Server-Side Firebase Authentication Adapter
Verifies Firebase ID tokens using Firebase Admin SDK (with revocation check)
when service account credentials are configured, or via Google's official JWKS
public keys when only FIREBASE_PROJECT_ID is configured.
"""
from dataclasses import dataclass
import json
import logging
import re
import secrets
import threading
from typing import Optional

import jwt
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from config import settings
from models import APIKey, User
from utils import generate_api_key, utcnow

logger = logging.getLogger("omnicore.firebase_auth")

_JWKS_URL = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
_jwks_client: Optional[PyJWKClient] = None
_firebase_lock = threading.Lock()
_firebase_app = None


@dataclass(frozen=True)
class FirebaseIdentity:
    uid: str
    email: str
    email_verified: bool
    name: str
    provider: str


def firebase_configured() -> bool:
    return bool(
        (settings.FIREBASE_PROJECT_ID or "").strip()
        or ((settings.FIREBASE_CLIENT_EMAIL or "").strip() and (settings.FIREBASE_PRIVATE_KEY or "").strip())
    )


def _private_key_pem() -> str:
    raw = (settings.FIREBASE_PRIVATE_KEY or "").strip()
    return raw.replace("\\n", "\n")


def _get_firebase_app():
    global _firebase_app
    if _firebase_app is not None:
        return _firebase_app
    project_id = (settings.FIREBASE_PROJECT_ID or "").strip()
    client_email = (settings.FIREBASE_CLIENT_EMAIL or "").strip()
    private_key = _private_key_pem()
    if not (project_id and client_email and private_key):
        return None

    with _firebase_lock:
        if _firebase_app is not None:
            return _firebase_app
        import firebase_admin
        from firebase_admin import credentials

        app_name = f"omnicore-{project_id}"
        try:
            _firebase_app = firebase_admin.get_app(app_name)
        except ValueError:
            cred = credentials.Certificate(
                {
                    "type": "service_account",
                    "project_id": project_id,
                    "client_email": client_email,
                    "private_key": private_key,
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            )
            _firebase_app = firebase_admin.initialize_app(cred, {"projectId": project_id}, name=app_name)
        return _firebase_app


def _verify_via_jwks(id_token: str, project_id: str) -> dict:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = PyJWKClient(_JWKS_URL)
    signing_key = _jwks_client.get_signing_key_from_jwt(id_token)
    return jwt.decode(
        id_token,
        signing_key.key,
        algorithms=["RS256"],
        audience=project_id,
        issuer=f"https://securetoken.google.com/{project_id}",
    )


def verify_firebase_token(id_token: str, *, check_revoked: bool = True) -> FirebaseIdentity:
    """
    Verify a Firebase ID token strictly on the server.
    Raises HTTP 503 if Firebase is unconfigured, HTTP 401 if invalid/expired/revoked.
    """
    token = (id_token or "").strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Firebase ID token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    project_id = (settings.FIREBASE_PROJECT_ID or "").strip()
    if not project_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Firebase authentication is not configured on this server.",
        )

    decoded: Optional[dict] = None
    fb_app = _get_firebase_app()
    if fb_app is not None:
        from firebase_admin import auth as fb_auth

        try:
            decoded = fb_auth.verify_id_token(token, app=fb_app, check_revoked=check_revoked)
        except (
            fb_auth.InvalidIdTokenError,
            fb_auth.ExpiredIdTokenError,
            fb_auth.RevokedIdTokenError,
            fb_auth.UserDisabledError,
            ValueError,
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid, expired, or revoked Firebase token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except Exception as exc:
            logger.warning("Firebase Admin verification unavailable (%s); trying public JWKS fallback.", exc)
            decoded = None

    if decoded is None:
        try:
            decoded = _verify_via_jwks(token, project_id)
        except InvalidTokenError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired Firebase token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except Exception as exc:
            logger.error("Firebase JWKS verification error: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to verify Firebase token.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    uid = str(decoded.get("uid") or decoded.get("sub") or "").strip()
    email = str(decoded.get("email") or "").strip().lower()
    if not uid or not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Firebase token is missing uid or verified email.",
        )

    firebase_meta = decoded.get("firebase") if isinstance(decoded.get("firebase"), dict) else {}
    provider = str(firebase_meta.get("sign_in_provider") or "firebase")
    return FirebaseIdentity(
        uid=uid,
        email=email,
        email_verified=bool(decoded.get("email_verified")),
        name=str(decoded.get("name") or "").strip(),
        provider=provider,
    )


def _unique_username(db: Session, base_hint: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", (base_hint or "").strip()).strip("_").lower()
    if len(cleaned) < 3:
        cleaned = f"univo_{cleaned}" if cleaned else "univo_user"
    base = cleaned[:24]
    candidate = base
    suffix = 1
    while db.query(User.id).filter_by(username=candidate).first() is not None:
        suffix_str = f"_{suffix}"
        candidate = f"{base[: 32 - len(suffix_str)]}{suffix_str}"
        suffix += 1
    return candidate


def _is_configured_admin(email: str, email_verified: bool) -> bool:
    if not email_verified or not email:
        return False
    admin_emails = {e.strip().lower() for e in (settings.ADMIN_EMAILS or "").split(",") if e.strip()}
    return email.strip().lower() in admin_emails


def upsert_firebase_user(db: Session, identity: FirebaseIdentity) -> tuple[User, bool, Optional[str], Optional[str]]:
    """
    Find or provision an OmniCore User mapped to a verified Firebase identity.
    Returns (user, created_new, raw_api_key_if_created, key_prefix_if_created).
    """
    from auth import DEFAULT_API_KEY_SCOPES, hash_password

    should_be_admin = _is_configured_admin(identity.email, identity.email_verified)

    user = db.query(User).filter_by(firebase_uid=identity.uid).first()
    if user is not None:
        if not user.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is inactive.")
        user.auth_provider = identity.provider[:32]
        user.is_verified = user.is_verified or identity.email_verified
        if should_be_admin and user.role != "admin":
            user.role = "admin"
        user.last_login = utcnow()
        return user, False, None, None

    # Link pre-existing local account ONLY when Firebase confirms email_verified
    existing_by_email = db.query(User).filter_by(email=identity.email).first()
    if existing_by_email is not None:
        if not identity.email_verified:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Verify your email address before linking your existing OmniCore account.",
            )
        if not existing_by_email.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is inactive.")
        existing_by_email.firebase_uid = identity.uid
        existing_by_email.auth_provider = identity.provider[:32]
        existing_by_email.is_verified = True
        if should_be_admin and existing_by_email.role != "admin":
            existing_by_email.role = "admin"
        existing_by_email.last_login = utcnow()
        return existing_by_email, False, None, None

    username_hint = identity.name or identity.email.split("@")[0]
    user = User(
        email=identity.email,
        username=_unique_username(db, username_hint),
        password_hash=hash_password(secrets.token_urlsafe(32)),
        firebase_uid=identity.uid,
        auth_provider=identity.provider[:32],
        role="admin" if should_be_admin else "user",
        is_verified=identity.email_verified,
        last_login=utcnow(),
    )
    db.add(user)
    db.flush()

    raw_key, key_hash, key_prefix = generate_api_key()
    db.add(
        APIKey(
            user_id=user.id,
            key_hash=key_hash,
            key_prefix=key_prefix,
            name="Univo Default Key",
            scopes=json.dumps(DEFAULT_API_KEY_SCOPES),
        )
    )
    return user, True, raw_key, key_prefix
