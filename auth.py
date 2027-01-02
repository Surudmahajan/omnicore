"""
OmniCore — Authentication & Authorization
PyJWT-based session authentication with Argon2id password hashing,
scoped API keys, refresh-token rotation + reuse detection, RBAC,
progressive lockout, and append-only audit logging.
"""
import hashlib
import json
import secrets
import uuid
from datetime import timedelta
from typing import Optional

import jwt
from jwt.exceptions import InvalidTokenError
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from config import settings
from database import get_db
from firebase_auth import firebase_configured, upsert_firebase_user, verify_firebase_token
from models import APIKey, AuditEvent, RefreshToken, User, _iso_utc
from rate_limit import get_client_ip, limiter
from utils import (
    Timer,
    ensure_utc,
    generate_api_key,
    success_response,
    utcnow,
    validate_email,
    validate_password,
    validate_username,
)

# ── Password Hashing (Argon2id only) ──────────────────────────────────────────

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_ph = PasswordHasher(
    time_cost=2,
    memory_cost=65536,  # 64 MB
    parallelism=2,
    hash_len=32,
    salt_len=16,
)


def hash_password(plain: str) -> str:
    return _ph.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return _ph.verify(hashed, plain)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


# Pre-computed dummy hash to equalize timing when login email does not exist
_DUMMY_HASH = _ph.hash("OmniCore-Dummy-Timing-Guard-!234")


# ── Audit Helper ──────────────────────────────────────────────────────────────

def record_audit_event(
    db: Session,
    action: str,
    actor_id: Optional[str] = None,
    actor_ip: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    detail: Optional[str] = None,
) -> None:
    db.add(
        AuditEvent(
            actor_id=actor_id,
            actor_ip=actor_ip,
            action=action,
            target_type=target_type,
            target_id=target_id,
            detail=detail,
        )
    )


# ── JWT & Refresh Token Helpers ───────────────────────────────────────────────

def _create_token(data: dict, expires_delta: timedelta) -> str:
    now = utcnow()
    payload = {
        **data,
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "iat": now,
        "nbf": now,
        "exp": now + expires_delta,
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def create_access_token(user: User) -> str:
    return _create_token(
        {
            "sub": user.id,
            "email": user.email,
            "role": user.role,
            "tv": user.token_version,
            "type": "access",
        },
        timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    )


def create_opaque_refresh_token() -> str:
    return secrets.token_urlsafe(48)


def decode_token(token: str) -> dict:
    """Decode and validate a JWT. Raises HTTPException on failure."""
    try:
        return jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
            issuer=settings.JWT_ISSUER,
            audience=settings.JWT_AUDIENCE,
        )
    except InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


# ── Bearer + HttpOnly Cookie Security Dependencies ────────────────────────────

_bearer = HTTPBearer(auto_error=False)
_SESSION_COOKIE = "omnicore_session"


def _set_session_cookie(response: Response, access_token: str) -> None:
    response.set_cookie(
        key=_SESSION_COOKIE,
        value=access_token,
        httponly=True,
        samesite="lax",
        secure=settings.is_production,
        path="/",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=_SESSION_COOKIE, path="/")


def _extract_token(request: Request, credentials: Optional[HTTPAuthorizationCredentials]) -> Optional[str]:
    if credentials and credentials.credentials:
        return credentials.credentials
    return request.cookies.get(_SESSION_COOKIE)


def _authenticate_jwt(token: str, db: Session) -> User:
    try:
        payload = decode_token(token)
        if payload.get("type") != "access":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Access token required.",
            )
        user = db.query(User).filter_by(id=payload.get("sub"), is_active=True).first()
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User not found.",
            )
        if payload.get("tv") != user.token_version:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has been invalidated.",
            )
        return user
    except HTTPException:
        # Allow direct Firebase ID tokens when configured (Univo / Verbatim / Desktop SSO)
        if firebase_configured():
            try:
                hdr = jwt.get_unverified_header(token)
            except Exception:
                hdr = {}
            if hdr.get("alg") == "RS256":
                identity = verify_firebase_token(token)
                user, _, _, _ = upsert_firebase_user(db, identity)
                db.commit()
                db.refresh(user)
                return user
        raise


def _authenticate_api_key(token: str, db: Session, required_scope: str = "datasets:read") -> User:
    key_hash = _hash_token(token)
    api_key = db.query(APIKey).filter_by(key_hash=key_hash, is_active=True).first()
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key.",
        )
    if api_key.expires_at and ensure_utc(api_key.expires_at) < utcnow():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key has expired.",
        )
    if required_scope and required_scope not in api_key.scopes_list:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API key lacks required scope.",
        )

    user = db.query(User).filter_by(id=api_key.user_id, is_active=True).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account is inactive.",
        )

    db.query(APIKey).filter_by(id=api_key.id).update(
        {APIKey.usage_count: APIKey.usage_count + 1, APIKey.last_used: utcnow()}
    )
    db.commit()
    return user


def get_current_session_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    """
    JWT/Firebase/HttpOnly-cookie session dependency for account and privileged routes.
    API keys are rejected here.
    """
    token = _extract_token(request, credentials)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if token.startswith("omni_"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session JWT required for this operation.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _authenticate_jwt(token, db)


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    """
    FastAPI dependency — resolves user from a JWT/Firebase Bearer token
    or a scoped OmniCore API key (omni_*).
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = credentials.credentials
    if token.startswith("omni_"):
        return _authenticate_api_key(token, db, required_scope="datasets:read")
    return _authenticate_jwt(token, db)


def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """
    Returns None when no Authorization header is sent.
    If credentials ARE provided, they must be valid (invalid/expired tokens raise 401).
    """
    if not credentials or not credentials.credentials:
        return None
    token = credentials.credentials
    if token.startswith("omni_"):
        return _authenticate_api_key(token, db, required_scope="datasets:read")
    return _authenticate_jwt(token, db)


def require_role(*roles: str):
    """RBAC dependency — enforces JWT session auth and role membership."""
    def _dep(current_user: User = Depends(get_current_session_user)) -> User:
        if current_user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions.",
            )
        return current_user

    return _dep


ALLOWED_API_KEY_SCOPES = ("datasets:read", "buildpilot:use", "extractor:write", "mcp:access")
DEFAULT_API_KEY_SCOPES = ["datasets:read", "mcp:access"]


def require_scope(required_scope: str):
    """
    FastAPI dependency — authenticates Bearer JWT/Firebase token OR omni_ API key carrying `required_scope`.
    """
    def _dep(
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
        db: Session = Depends(get_db),
    ) -> User:
        if not credentials or not credentials.credentials:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token = credentials.credentials
        if token.startswith("omni_"):
            return _authenticate_api_key(token, db, required_scope=required_scope)
        return _authenticate_jwt(token, db)

    return _dep


# ── Pydantic Schemas ──────────────────────────────────────────────────────────

class FirebaseAuthRequest(BaseModel):
    id_token: Optional[str] = Field(None, min_length=20, max_length=8192)

class RegisterRequest(BaseModel):
    email: str = Field(..., max_length=254)
    username: str = Field(..., max_length=32)
    password: str = Field(..., max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(..., max_length=254)
    password: str = Field(..., max_length=128)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=10, max_length=512)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., max_length=128)
    new_password: str = Field(..., max_length=128)


class CreateAPIKeyRequest(BaseModel):
    name: str = Field("Default Key", min_length=1, max_length=100)
    expires_in_days: Optional[int] = Field(90, ge=1, le=365)
    scopes: Optional[list[str]] = None


# ── Router ────────────────────────────────────────────────────────────────────

router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.post("/register")
@limiter.limit(settings.RATE_LIMIT_AUTH)
def register(request: Request, body: RegisterRequest, db: Session = Depends(get_db)):
    """Register a new developer account."""
    with Timer() as t:
        email = validate_email(body.email)
        username = validate_username(body.username)
        validate_password(body.password)

        cloud_reg_data = None
        if settings.DESKTOP_MODE and settings.DESKTOP_REMOTE_API_URL:
            from desktop_bridge import sync_cloud_user_to_local_db, try_cloud_auth
            cloud_reg_data = try_cloud_auth("register", {"email": email, "username": username, "password": body.password})
            if cloud_reg_data is not None:
                user = sync_cloud_user_to_local_db(
                    db,
                    email=email,
                    username=username,
                    plain_password=body.password,
                    cloud_user=cloud_reg_data.get("user"),
                )
                raw_key, key_hash, key_prefix = generate_api_key()
                api_key = APIKey(
                    user_id=user.id,
                    key_hash=key_hash,
                    key_prefix=key_prefix,
                    name="Desktop Key",
                    scopes=json.dumps(DEFAULT_API_KEY_SCOPES),
                    expires_at=utcnow() + timedelta(days=90),
                )
                db.add(api_key)
                refresh_raw = create_opaque_refresh_token()
                db.add(
                    RefreshToken(
                        user_id=user.id,
                        family_id=str(uuid.uuid4()),
                        token_hash=_hash_token(refresh_raw),
                        expires_at=utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
                    )
                )
                db.commit()
                db.refresh(user)
                return success_response(
                    data={
                        "user": {
                            "id": user.id,
                            "email": user.email,
                            "username": user.username,
                            "role": user.role,
                            "plan_tier": user.plan_tier,
                            "is_test_user": user.is_test_user,
                            "is_subscription_exempt": user.is_subscription_exempt,
                            "created_at": _iso_utc(user.created_at),
                        },
                        "access_token": create_access_token(user),
                        "refresh_token": refresh_raw,
                        "token_type": "bearer",
                        "api_key": raw_key,
                        "api_key_prefix": key_prefix,
                        "cloud_linked": True,
                        "cloud_api_key": cloud_reg_data.get("api_key"),
                    },
                    message="Account created and linked to OmniCore Cloud.",
                    execution_time_ms=t.elapsed_ms,
                )

        # Generic message avoids enumerating whether email or username already exists
        email_taken = db.query(User.id).filter_by(email=email).first() is not None
        user_taken = db.query(User.id).filter_by(username=username).first() is not None
        if email_taken or user_taken:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Unable to register with the provided details.",
            )

        user = User(
            email=email,
            username=username,
            password_hash=hash_password(body.password),
            role="user",
        )
        db.add(user)
        db.flush()

        # Generate one universal scoped API key on registration (single atomic transaction)
        raw_key, key_hash, key_prefix = generate_api_key()
        api_key = APIKey(
            user_id=user.id,
            key_hash=key_hash,
            key_prefix=key_prefix,
            name="Default Key",
            scopes=json.dumps(DEFAULT_API_KEY_SCOPES),
            expires_at=utcnow() + timedelta(days=90),
        )
        db.add(api_key)

        refresh_raw = create_opaque_refresh_token()
        rt = RefreshToken(
            user_id=user.id,
            family_id=str(uuid.uuid4()),
            token_hash=_hash_token(refresh_raw),
            expires_at=utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
        db.add(rt)

        record_audit_event(
            db,
            action="auth.register",
            actor_id=user.id,
            actor_ip=get_client_ip(request),
            target_type="user",
            target_id=user.id,
        )
        db.commit()
        db.refresh(user)

        access_token = create_access_token(user)

    return success_response(
        data={
            "user": {
                "id": user.id,
                "email": user.email,
                "username": user.username,
                "role": user.role,
                "plan_tier": user.plan_tier,
                "is_test_user": user.is_test_user,
                "is_subscription_exempt": user.is_subscription_exempt,
                "created_at": _iso_utc(user.created_at),
            },
            "access_token": access_token,
            "refresh_token": refresh_raw,
            "token_type": "bearer",
            "api_key": raw_key,   # shown once — never stored in plaintext
            "api_key_prefix": key_prefix,
        },
        message="Account created successfully.",
        execution_time_ms=t.elapsed_ms,
    )


@router.post("/login")
@limiter.limit(settings.RATE_LIMIT_AUTH)
def login(request: Request, body: LoginRequest, db: Session = Depends(get_db)):
    """Authenticate with email and password, return JWT access + opaque refresh token."""
    with Timer() as t:
        email = validate_email(body.email)
        if settings.DESKTOP_MODE and settings.DESKTOP_REMOTE_API_URL:
            from desktop_bridge import sync_cloud_user_to_local_db, try_cloud_auth
            cloud_login = try_cloud_auth("login", {"email": email, "password": body.password})
            if cloud_login is not None:
                c_user = cloud_login.get("user") or {}
                sync_cloud_user_to_local_db(
                    db,
                    email=email,
                    username=c_user.get("username") or email.split("@")[0],
                    plain_password=body.password,
                    cloud_user=c_user,
                )

        user = db.query(User).filter_by(email=email, is_active=True).first()
        client_ip = get_client_ip(request)

        if not user:
            # Equalize response timing with Argon2id verification
            verify_password(body.password, _DUMMY_HASH)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
            )

        if user.locked_until and ensure_utc(user.locked_until) > utcnow():
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Account temporarily locked due to repeated failed attempts. Try again later.",
            )

        if not verify_password(body.password, user.password_hash):
            user.failed_login_count += 1
            if user.failed_login_count >= 5:
                user.locked_until = utcnow() + timedelta(minutes=15)
            record_audit_event(
                db,
                action="auth.login_failed",
                actor_id=user.id,
                actor_ip=client_ip,
                target_type="user",
                target_id=user.id,
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
            )

        user.failed_login_count = 0
        user.locked_until = None
        user.last_login = utcnow()

        refresh_raw = create_opaque_refresh_token()
        rt = RefreshToken(
            user_id=user.id,
            family_id=str(uuid.uuid4()),
            token_hash=_hash_token(refresh_raw),
            expires_at=utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
        db.add(rt)
        record_audit_event(
            db,
            action="auth.login",
            actor_id=user.id,
            actor_ip=client_ip,
            target_type="user",
            target_id=user.id,
        )
        db.commit()

        access_token = create_access_token(user)

    return success_response(
        data={
            "user": {
                "id": user.id,
                "email": user.email,
                "username": user.username,
                "role": user.role,
                "plan_tier": user.plan_tier,
                "is_test_user": user.is_test_user,
                "is_subscription_exempt": user.is_subscription_exempt,
                "last_login": _iso_utc(user.last_login),
            },
            "access_token": access_token,
            "refresh_token": refresh_raw,
            "token_type": "bearer",
        },
        message="Login successful.",
        execution_time_ms=t.elapsed_ms,
    )


@router.post("/refresh")
@limiter.limit(settings.RATE_LIMIT_AUTH)
def refresh_token(request: Request, body: RefreshRequest, db: Session = Depends(get_db)):
    """Exchange a valid refresh token for a rotated pair, with reuse detection."""
    with Timer() as t:
        token_hash = _hash_token(body.refresh_token)
        rt = db.query(RefreshToken).filter_by(token_hash=token_hash).first()

        if not rt or ensure_utc(rt.expires_at) < utcnow():
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token is invalid or expired.",
            )

        # Reuse detection: revoked refresh token presented again -> compromise!
        if rt.revoked:
            now = utcnow()
            db.query(RefreshToken).filter_by(family_id=rt.family_id, revoked=False).update(
                {RefreshToken.revoked: True, RefreshToken.revoked_at: now}
            )
            record_audit_event(
                db,
                action="auth.refresh_reuse_detected",
                actor_id=rt.user_id,
                actor_ip=get_client_ip(request),
                target_type="refresh_family",
                target_id=rt.family_id,
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token has already been used. Session family revoked.",
            )

        user = db.query(User).filter_by(id=rt.user_id, is_active=True).first()
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User not found.",
            )

        # Rotate refresh token within same family
        rt.revoked = True
        rt.revoked_at = utcnow()

        new_refresh_raw = create_opaque_refresh_token()
        new_rt = RefreshToken(
            user_id=user.id,
            family_id=rt.family_id,
            token_hash=_hash_token(new_refresh_raw),
            expires_at=utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
        db.add(new_rt)
        db.commit()

        new_access = create_access_token(user)

    return success_response(
        data={
            "access_token": new_access,
            "refresh_token": new_refresh_raw,
            "token_type": "bearer",
        },
        message="Token refreshed.",
        execution_time_ms=t.elapsed_ms,
    )


@router.get("/firebase-config")
def firebase_web_config():
    """Return non-secret Firebase Web App config so Univo/OmniCore frontends stay aligned."""
    configured = bool(
        (settings.FIREBASE_PROJECT_ID or "").strip()
        and (settings.FIREBASE_WEB_API_KEY or "").strip()
        and (settings.FIREBASE_WEB_APP_ID or "").strip()
    )
    return success_response(
        data={
            "configured": configured,
            "apiKey": settings.FIREBASE_WEB_API_KEY or "",
            "authDomain": settings.FIREBASE_WEB_AUTH_DOMAIN or "",
            "projectId": settings.FIREBASE_PROJECT_ID or "",
            "appId": settings.FIREBASE_WEB_APP_ID or "",
            "univoUrl": settings.UNIVO_APP_URL,
        }
    )


def _complete_firebase_signin(
    request: Request,
    response: Response,
    body: Optional[FirebaseAuthRequest],
    credentials: Optional[HTTPAuthorizationCredentials],
    db: Session,
) -> dict:
    from billing import get_user_usage_summary

    with Timer() as t:
        raw_token = ((body.id_token if body else None) or (credentials.credentials if credentials else None) or "").strip()
        identity = verify_firebase_token(raw_token)
        user, created_new, raw_key, key_prefix = upsert_firebase_user(db, identity)

        refresh_raw = create_opaque_refresh_token()
        rt = RefreshToken(
            user_id=user.id,
            family_id=str(uuid.uuid4()),
            token_hash=_hash_token(refresh_raw),
            expires_at=utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
        db.add(rt)
        record_audit_event(
            db,
            action="auth.firebase_register" if created_new else "auth.firebase_login",
            actor_id=user.id,
            actor_ip=get_client_ip(request),
            target_type="user",
            target_id=user.id,
            detail=f"provider={identity.provider}",
        )
        db.commit()
        db.refresh(user)

        access_token = create_access_token(user)
        _set_session_cookie(response, access_token)

        api_keys = (
            db.query(APIKey)
            .filter_by(user_id=user.id, is_active=True)
            .order_by(APIKey.created_at.desc())
            .all()
        )
        data: dict = {
            "user": {
                "id": user.id,
                "email": user.email,
                "username": user.username,
                "firebase_uid": user.firebase_uid,
                "auth_provider": user.auth_provider,
                "role": user.role,
                "plan_tier": user.plan_tier,
                "is_test_user": user.is_test_user,
                "is_subscription_exempt": user.is_subscription_exempt,
                "is_verified": user.is_verified,
                "created_at": _iso_utc(user.created_at),
                "last_login": _iso_utc(user.last_login),
            },
            "access_token": access_token,
            "refresh_token": refresh_raw,
            "token_type": "bearer",
            "created_new": created_new,
            "billing": get_user_usage_summary(db, user),
            "api_keys": [
                {
                    "id": k.id,
                    "name": k.name,
                    "key_prefix": k.key_prefix,
                    "scopes": k.scopes_list,
                    "expires_at": _iso_utc(k.expires_at),
                    "usage_count": k.usage_count,
                    "last_used": _iso_utc(k.last_used),
                    "created_at": _iso_utc(k.created_at),
                }
                for k in api_keys
            ],
        }
        if raw_key:
            data["api_key"] = raw_key
            data["api_key_prefix"] = key_prefix

    return success_response(
        data=data,
        message="Signed in with Univo Firebase identity.",
        execution_time_ms=t.elapsed_ms,
    )


@router.post("/firebase")
@limiter.limit(settings.RATE_LIMIT_AUTH)
def firebase_sign_in(
    request: Request,
    response: Response,
    body: Optional[FirebaseAuthRequest] = None,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(get_db),
):
    """Verify a Firebase ID token server-side, sync User + quotas, and issue an HttpOnly session cookie."""
    return _complete_firebase_signin(request, response, body, credentials, db)


@router.post("/univo-handoff")
@limiter.limit(settings.RATE_LIMIT_AUTH)
def univo_handoff(
    request: Request,
    response: Response,
    body: Optional[FirebaseAuthRequest] = None,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(get_db),
):
    """Univo ecosystem cross-app SSO handoff endpoint (verified server-side via Firebase Admin SDK)."""
    return _complete_firebase_signin(request, response, body, credentials, db)


@router.post("/logout")
def logout(
    response: Response,
    body: RefreshRequest,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Revoke the provided refresh token."""
    token_hash = _hash_token(body.refresh_token)
    rt = db.query(RefreshToken).filter_by(
        token_hash=token_hash, user_id=current_user.id, revoked=False
    ).first()
    if rt:
        rt.revoked = True
        rt.revoked_at = utcnow()
        db.commit()
    _clear_session_cookie(response)
    return success_response(message="Logged out successfully.")


@router.post("/logout-all")
def logout_all(
    request: Request,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Invalidate all active access & refresh tokens for the user."""
    now = utcnow()
    current_user.token_version += 1
    db.query(RefreshToken).filter_by(user_id=current_user.id, revoked=False).update(
        {RefreshToken.revoked: True, RefreshToken.revoked_at: now}
    )
    record_audit_event(
        db,
        action="auth.logout_all",
        actor_id=current_user.id,
        actor_ip=get_client_ip(request),
        target_type="user",
        target_id=current_user.id,
    )
    db.commit()
    return success_response(message="All sessions invalidated.")


@router.post("/change-password")
@limiter.limit(settings.RATE_LIMIT_AUTH)
def change_password(
    request: Request,
    body: ChangePasswordRequest,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Change password and revoke all existing sessions."""
    if not verify_password(body.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect.",
        )
    validate_password(body.new_password)
    now = utcnow()
    current_user.password_hash = hash_password(body.new_password)
    current_user.token_version += 1
    db.query(RefreshToken).filter_by(user_id=current_user.id, revoked=False).update(
        {RefreshToken.revoked: True, RefreshToken.revoked_at: now}
    )
    record_audit_event(
        db,
        action="auth.change_password",
        actor_id=current_user.id,
        actor_ip=get_client_ip(request),
        target_type="user",
        target_id=current_user.id,
    )
    db.commit()
    return success_response(message="Password updated. Please sign in again.")


@router.get("/me")
def get_me(current_user: User = Depends(get_current_session_user), db: Session = Depends(get_db)):
    """Return the authenticated user's profile (JWT session only)."""
    api_keys = (
        db.query(APIKey)
        .filter_by(user_id=current_user.id, is_active=True)
        .order_by(APIKey.created_at.desc())
        .all()
    )
    return success_response(
        data={
            "id": current_user.id,
            "email": current_user.email,
            "username": current_user.username,
            "role": current_user.role,
            "plan_tier": current_user.plan_tier,
            "is_test_user": current_user.is_test_user,
            "is_subscription_exempt": current_user.is_subscription_exempt,
            "is_active": current_user.is_active,
            "created_at": _iso_utc(current_user.created_at),
            "last_login": _iso_utc(current_user.last_login),
            "api_keys": [
                {
                    "id": k.id,
                    "name": k.name,
                    "key_prefix": k.key_prefix,
                    "scopes": k.scopes_list,
                    "expires_at": _iso_utc(k.expires_at),
                    "usage_count": k.usage_count,
                    "last_used": _iso_utc(k.last_used),
                    "created_at": _iso_utc(k.created_at),
                }
                for k in api_keys
            ],
        }
    )


@router.post("/api-keys")
def create_api_key(
    body: CreateAPIKeyRequest,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Generate a new scoped API key (JWT session only)."""
    from billing import enforce_api_key_limit
    enforce_api_key_limit(db, current_user)

    chosen_scopes = DEFAULT_API_KEY_SCOPES
    if body.scopes is not None:
        cleaned = list(dict.fromkeys(s.strip() for s in body.scopes if isinstance(s, str) and s.strip()))
        invalid = [s for s in cleaned if s not in ALLOWED_API_KEY_SCOPES]
        if not cleaned or invalid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid API key scopes. Allowed: {', '.join(ALLOWED_API_KEY_SCOPES)}.",
            )
        chosen_scopes = cleaned

    raw_key, key_hash, key_prefix = generate_api_key()
    expires_at = utcnow() + timedelta(days=body.expires_in_days) if body.expires_in_days else None
    api_key = APIKey(
        user_id=current_user.id,
        key_hash=key_hash,
        key_prefix=key_prefix,
        name=body.name.strip()[:100],
        scopes=json.dumps(chosen_scopes),
        expires_at=expires_at,
    )
    db.add(api_key)
    db.commit()

    return success_response(
        data={
            "id": api_key.id,
            "name": api_key.name,
            "api_key": raw_key,         # shown once — never stored
            "key_prefix": key_prefix,
            "scopes": api_key.scopes_list,
            "expires_at": _iso_utc(api_key.expires_at),
            "created_at": _iso_utc(api_key.created_at),
        },
        message="API key generated. Copy it now — it will not be shown again.",
    )


@router.delete("/api-keys/{key_id}")
def revoke_api_key(
    key_id: str,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Revoke (deactivate) an API key belonging to the current user (JWT session only)."""
    api_key = db.query(APIKey).filter_by(id=key_id, user_id=current_user.id).first()
    if not api_key:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found.")
    api_key.is_active = False
    db.commit()
    return success_response(message="API key revoked successfully.")
