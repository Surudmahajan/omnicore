"""
OmniCore — Cloud-PC Hybrid Bridge (Update 2 Phase 2)
Connects OmniCore.exe (DESKTOP_MODE=true) to the OmniCore Cloud API (Render + Neon)
for unified sign-in, API key authority, quota sync, and protected BuildPilot AI delegation
without ever shipping developer API keys inside the desktop binary.

Also supports optional local BYOK (Bring Your Own Key) stored solely in the user's
local AppData folder (%LOCALAPPDATA%/OmniCore/byok_keys.json).
"""
import json
import logging
import os
from pathlib import Path
import secrets
import time
from typing import Any, Optional
from urllib.parse import quote
import webbrowser

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse
import httpx
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from config import settings
from database import get_db
from utils import success_response

logger = logging.getLogger("omnicore.desktop_bridge")

router = APIRouter(prefix="/desktop", tags=["Desktop Cloud Bridge"])


def _desktop_data_dir() -> Path:
    """Resolve user-local AppData directory matching desktop_app.py."""
    base_cache = Path(settings.DATASET_STORAGE_PATH or "./data/cache").resolve()
    if base_cache.name == "cache":
        return base_cache.parent
    return base_cache


def _cloud_session_path() -> Path:
    return _desktop_data_dir() / "cloud_session.json"


def _byok_path() -> Path:
    return _desktop_data_dir() / "byok_keys.json"


def _read_json(path: Path) -> dict:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception as exc:
        logger.warning("Failed reading %s: %s", path.name, exc)
    return {}


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _remote_base() -> Optional[str]:
    if not settings.DESKTOP_MODE:
        return None
    raw = (settings.DESKTOP_REMOTE_API_URL or "").strip().rstrip("/")
    return raw or None


def load_saved_byok_into_settings() -> dict[str, bool]:
    """Load user's own local BYOK keys (if set) into runtime desktop settings."""
    if not settings.DESKTOP_MODE:
        return {"openrouter": False, "nvidia": False}
    data = _read_json(_byok_path())
    or_key = (data.get("openrouter_api_key") or "").strip()
    nv_key = (data.get("nvidia_api_key") or "").strip()
    if or_key:
        settings.OPENROUTER_API_KEY = or_key
    if nv_key:
        settings.NVIDIA_API_KEY = nv_key
    return {"openrouter": bool(or_key), "nvidia": bool(nv_key)}


def get_cloud_session() -> dict:
    """Return persisted Cloud session payload (empty dict if disconnected)."""
    if not settings.DESKTOP_MODE:
        return {}
    return _read_json(_cloud_session_path())


def save_cloud_session(payload: dict) -> None:
    if not settings.DESKTOP_MODE:
        return
    _write_json(_cloud_session_path(), payload)


def clear_cloud_session() -> None:
    path = _cloud_session_path()
    if path.exists():
        path.unlink(missing_ok=True)


def is_cloud_connected() -> bool:
    sess = get_cloud_session()
    return bool(_remote_base() and sess.get("access_token"))


def sync_cloud_user_to_local_db(
    db: Session,
    *,
    email: str,
    username: str,
    plain_password: Optional[str] = None,
    cloud_user: Optional[dict] = None,
):
    """Ensure a local SQLite mirror user exists & reflects latest cloud plan/role."""
    from auth import hash_password
    from models import User

    norm_email = email.strip().lower()
    user = db.query(User).filter_by(email=norm_email).first()
    cloud_plan = ((cloud_user or {}).get("plan_tier") or "free").lower()
    cloud_role = (cloud_user or {}).get("role") or "user"
    cloud_exempt = bool((cloud_user or {}).get("is_test_user"))

    if not user:
        candidate_username = username.strip()
        if db.query(User.id).filter_by(username=candidate_username).first():
            candidate_username = f"{candidate_username[:24]}_pc"
        user = User(
            email=norm_email,
            username=candidate_username,
            password_hash=hash_password(plain_password or os.urandom(24).hex()),
            role=cloud_role if cloud_role in ("user", "admin") else "user",
            plan_tier=cloud_plan if cloud_plan in ("free", "pro", "enterprise", "max", "exempt") else "free",
            is_test_user=False,  # Local SQLite keeps single-test-user invariant cleanly
        )
        db.add(user)
    else:
        if plain_password:
            user.password_hash = hash_password(plain_password)
        if cloud_plan in ("free", "pro", "enterprise", "max", "exempt"):
            user.plan_tier = "exempt" if cloud_exempt else cloud_plan
        if cloud_role in ("user", "admin"):
            user.role = cloud_role
    db.commit()
    db.refresh(user)
    return user


def try_cloud_auth(endpoint: str, payload: dict, timeout_s: float = 10.0) -> Optional[dict]:
    """
    Attempt login/register against configured DESKTOP_REMOTE_API_URL.
    Returns parsed 'data' dict on 200, raises HTTPException on 4xx rejection,
    and returns None when offline/unreachable so local SQLite fallback can run.
    """
    base = _remote_base()
    if not base:
        return None

    try:
        resp = httpx.post(f"{base}/api/v1/auth/{endpoint}", json=payload, timeout=timeout_s)
    except httpx.RequestError as exc:
        logger.info("Cloud auth unavailable (%s); falling back to local desktop auth.", exc)
        return None

    if resp.status_code == 200:
        data = resp.json().get("data") or {}
        save_cloud_session(
            {
                "remote_url": base,
                "access_token": data.get("access_token"),
                "refresh_token": data.get("refresh_token"),
                "user": data.get("user") or {},
            }
        )
        return data

    if resp.status_code in (400, 401, 403, 409, 422, 429):
        detail = "Cloud authentication failed."
        try:
            detail = resp.json().get("detail") or detail
        except Exception:
            pass
        raise HTTPException(status_code=resp.status_code, detail=detail)

    logger.warning("Cloud auth returned %s; falling back to local desktop auth.", resp.status_code)
    return None


async def cloud_request(
    method: str,
    api_path: str,
    *,
    json_body: Optional[dict] = None,
    timeout_s: float = 20.0,
) -> httpx.Response:
    """Perform an authenticated request to DESKTOP_REMOTE_API_URL with automatic token refresh."""
    base = _remote_base()
    sess = get_cloud_session()
    token = sess.get("access_token")
    if not base or not token:
        raise HTTPException(status_code=401, detail="Not signed into OmniCore Cloud.")

    url = f"{base}{api_path}"
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.request(
            method,
            url,
            json=json_body,
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code == 401 and sess.get("refresh_token"):
            ref = await client.post(
                f"{base}/api/v1/auth/refresh",
                json={"refresh_token": sess["refresh_token"]},
            )
            if ref.status_code == 200:
                ref_data = ref.json().get("data") or {}
                sess["access_token"] = ref_data.get("access_token")
                sess["refresh_token"] = ref_data.get("refresh_token")
                if ref_data.get("user"):
                    sess["user"] = ref_data["user"]
                save_cloud_session(sess)
                resp = await client.request(
                    method,
                    url,
                    json=json_body,
                    headers={"Authorization": f"Bearer {sess['access_token']}"},
                )
        return resp


async def proxy_buildpilot(prompt_input: str) -> Optional[dict]:
    """
    Delegate BuildPilot AI generation to the user's authenticated OmniCore Cloud session.
    Keeps all server OpenRouter/NVIDIA keys safely on Render behind user auth & quotas.
    """
    if not is_cloud_connected():
        return None
    try:
        resp = await cloud_request(
            "POST",
            "/api/v1/buildpilot/analyze",
            json_body={"input": prompt_input},
            timeout_s=30.0,
        )
        if resp.status_code == 200:
            bp = (resp.json().get("data") or {}).copy()
            bp["_source"] = "cloud_ai"
            return bp
        if resp.status_code == 429:
            logger.warning("Cloud BuildPilot quota reached; falling back to local blueprint engine.")
            return None
        logger.warning("Cloud BuildPilot returned HTTP %s; using local fallback.", resp.status_code)
    except Exception as exc:
        logger.info("Cloud BuildPilot delegation unreachable (%s); using local fallback.", exc)
    return None


async def proxy_extractor_ai(
    compact_text: str,
    dom_outline: str,
    prompt: str,
) -> Optional[dict]:
    """
    Delegate AI URL-to-JSON schema/selector inference to the user's authenticated
    OmniCore Cloud session so Desktop keeps zero LLM API keys locally.
    """
    if not is_cloud_connected():
        return None
    try:
        resp = await cloud_request(
            "POST",
            "/api/v1/my-datasets/ai-assist",
            json_body={
                "compact_text": compact_text[:10_000],
                "dom_outline": dom_outline[:8_000],
                "prompt": prompt[:300],
            },
            timeout_s=28.0,
        )
        if resp.status_code == 200:
            data = resp.json().get("data")
            if isinstance(data, dict):
                return data
    except Exception as exc:
        logger.info("Cloud extractor AI delegation skipped (%s).", exc)
    return None


def download_cloud_dataset_bundle(
    slug: str,
    version: str = "latest",
    expected_hash: Optional[str] = None,
) -> Optional[str]:
    """
    Download a verified Parquet dataset bundle from DESKTOP_REMOTE_API_URL into local PC cache.
    Enables private HF/Backblaze registries without shipping storage keys inside OmniCore.exe.
    """
    base = _remote_base()
    sess = get_cloud_session()
    token = sess.get("access_token")
    if not base or not token:
        return None

    from storage import _matches_expected_hash, safe_segment

    safe_slug = safe_segment(slug)
    safe_ver = safe_segment(version)
    cache_dir = Path(settings.DATASET_STORAGE_PATH or "./data/cache").resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = (cache_dir / f"{safe_slug}_{safe_ver}.parquet").resolve()
    if not dest.is_relative_to(cache_dir):
        return None

    url = f"{base}/api/v1/datasets/{safe_slug}/bundle"
    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.get(url, headers={"Authorization": f"Bearer {token}"})
            if resp.status_code == 401 and sess.get("refresh_token"):
                ref = client.post(f"{base}/api/v1/auth/refresh", json={"refresh_token": sess["refresh_token"]})
                if ref.status_code == 200:
                    ref_data = ref.json().get("data") or {}
                    sess["access_token"] = ref_data.get("access_token")
                    sess["refresh_token"] = ref_data.get("refresh_token")
                    save_cloud_session(sess)
                    resp = client.get(url, headers={"Authorization": f"Bearer {sess['access_token']}"})
            if resp.status_code != 200 or not resp.content:
                return None

            tmp_dest = dest.with_suffix(".parquet.part")
            tmp_dest.write_bytes(resp.content)
            header_hash = resp.headers.get("x-omnicore-sha256") or expected_hash
            if not _matches_expected_hash(tmp_dest, header_hash):
                logger.warning("Cloud bundle SHA-256 mismatch for %s; rejecting.", slug)
                tmp_dest.unlink(missing_ok=True)
                return None
            tmp_dest.replace(dest)
            return str(dest)
    except Exception as exc:
        logger.info("Cloud bundle pull skipped for %s (%s); falling back locally.", slug, exc)
        return None


# ── Desktop Bridge API Endpoints ──────────────────────────────────────────────

def _require_desktop_mode() -> str:
    if not settings.DESKTOP_MODE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Desktop cloud bridge endpoints are available only in Desktop App mode.",
        )
    return _remote_base() or ""


class CloudLoginBody(BaseModel):
    email: str = Field(..., max_length=254)
    password: str = Field(..., max_length=128)


class CloudRegisterBody(BaseModel):
    email: str = Field(..., max_length=254)
    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)


class BYOKBody(BaseModel):
    openrouter_api_key: Optional[str] = Field(None, max_length=300)
    nvidia_api_key: Optional[str] = Field(None, max_length=300)


class CloudAPIKeyBody(BaseModel):
    name: str = Field("Desktop Key", min_length=1, max_length=100)


@router.get("/cloud/status")
def desktop_cloud_status():
    """Return Desktop Cloud-link state and masked BYOK presence."""
    _require_desktop_mode()
    sess = get_cloud_session()
    byok = load_saved_byok_into_settings()
    return success_response(
        data={
            "desktop_mode": True,
            "remote_api_url": _remote_base(),
            "cloud_connected": is_cloud_connected(),
            "cloud_user": sess.get("user") if is_cloud_connected() else None,
            "byok_configured": byok,
        }
    )


@router.post("/cloud/login")
def desktop_cloud_login(body: CloudLoginBody, db: Session = Depends(get_db)):
    """Sign into OmniCore Cloud from Desktop and mirror session locally."""
    remote = _require_desktop_mode()
    if not remote:
        raise HTTPException(status_code=503, detail="DESKTOP_REMOTE_API_URL is not configured.")
    data = try_cloud_auth("login", {"email": body.email, "password": body.password})
    if data is None:
        raise HTTPException(status_code=503, detail="Unable to reach OmniCore Cloud server.")
    c_user = data.get("user") or {}
    local_user = sync_cloud_user_to_local_db(
        db,
        email=c_user.get("email", body.email),
        username=c_user.get("username", body.email.split("@")[0]),
        plain_password=body.password,
        cloud_user=c_user,
    )
    return success_response(
        data={"cloud_connected": True, "remote_api_url": remote, "cloud_user": c_user, "local_user_id": local_user.id},
        message="Signed in to OmniCore Cloud.",
    )


@router.post("/cloud/register")
def desktop_cloud_register(body: CloudRegisterBody, db: Session = Depends(get_db)):
    """Register an account on OmniCore Cloud from Desktop and mirror locally."""
    remote = _require_desktop_mode()
    if not remote:
        raise HTTPException(status_code=503, detail="DESKTOP_REMOTE_API_URL is not configured.")
    data = try_cloud_auth(
        "register",
        {"email": body.email, "username": body.username, "password": body.password},
    )
    if data is None:
        raise HTTPException(status_code=503, detail="Unable to reach OmniCore Cloud server.")
    c_user = data.get("user") or {}
    local_user = sync_cloud_user_to_local_db(
        db,
        email=c_user.get("email", body.email),
        username=c_user.get("username", body.username),
        plain_password=body.password,
        cloud_user=c_user,
    )
    return success_response(
        data={
            "cloud_connected": True,
            "remote_api_url": remote,
            "cloud_user": c_user,
            "cloud_api_key": data.get("api_key"),
            "local_user_id": local_user.id,
        },
        message="Cloud account created and linked to Desktop.",
    )


@router.post("/cloud/logout")
def desktop_cloud_logout():
    _require_desktop_mode()
    clear_cloud_session()
    return success_response(data={"cloud_connected": False}, message="Disconnected from OmniCore Cloud.")


@router.get("/cloud/api-keys")
async def desktop_cloud_list_keys():
    """Fetch user's cloud API keys registered in Neon via Cloud session."""
    _require_desktop_mode()
    resp = await cloud_request("GET", "/api/v1/auth/me")
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail="Failed to fetch cloud API keys.")
    data = resp.json().get("data") or {}
    return success_response(data={"api_keys": data.get("api_keys", []), "plan_tier": data.get("plan_tier")})


@router.post("/cloud/api-keys")
async def desktop_cloud_create_key(body: CloudAPIKeyBody):
    """Mint a real Cloud API key (registered in Neon DB) from the Desktop app."""
    _require_desktop_mode()
    resp = await cloud_request("POST", "/api/v1/auth/api-keys", json_body={"name": body.name})
    if resp.status_code != 200:
        detail = "Failed to create cloud API key."
        try:
            detail = resp.json().get("detail") or detail
        except Exception:
            pass
        raise HTTPException(status_code=resp.status_code, detail=detail)
    return resp.json()


@router.post("/byok")
def desktop_set_byok(body: BYOKBody):
    """Save user's own personal OpenRouter/NVIDIA keys locally in AppData (zero server exposure)."""
    _require_desktop_mode()
    existing = _read_json(_byok_path())
    if body.openrouter_api_key is not None:
        val = body.openrouter_api_key.strip()
        existing["openrouter_api_key"] = val
        settings.OPENROUTER_API_KEY = val or None
    if body.nvidia_api_key is not None:
        val = body.nvidia_api_key.strip()
        existing["nvidia_api_key"] = val
        settings.NVIDIA_API_KEY = val or None
    _write_json(_byok_path(), existing)
    return success_response(
        data={
            "byok_configured": {
                "openrouter": bool((existing.get("openrouter_api_key") or "").strip()),
                "nvidia": bool((existing.get("nvidia_api_key") or "").strip()),
            }
        },
        message="Local BYOK keys updated.",
    )


@router.delete("/byok")
def desktop_clear_byok():
    _require_desktop_mode()
    path = _byok_path()
    if path.exists():
        path.unlink(missing_ok=True)
    settings.OPENROUTER_API_KEY = None
    settings.NVIDIA_API_KEY = None
    return success_response(data={"byok_configured": {"openrouter": False, "nvidia": False}})


def _parse_semver(raw: str) -> tuple[int, ...]:
    nums: list[int] = []
    for part in (raw or "").lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    return tuple(nums or [0])


@router.get("/update-check")
def desktop_update_check():
    """Non-blocking GitHub Releases version check for OmniCore.exe (never auto-executes)."""
    _require_desktop_mode()
    current = settings.APP_VERSION
    release_url = "https://github.com/Surudmahajan/omnicore/releases"
    try:
        resp = httpx.get(
            "https://api.github.com/repos/Surudmahajan/omnicore/releases/latest",
            headers={"Accept": "application/vnd.github+json"},
            timeout=5.0,
        )
        if resp.status_code == 200:
            payload = resp.json()
            latest = str(payload.get("tag_name") or current).lstrip("vV")
            return success_response(
                data={
                    "current_version": current,
                    "latest_version": latest,
                    "update_available": _parse_semver(latest) > _parse_semver(current),
                    "release_url": payload.get("html_url") or release_url,
                    "checked_source": "github_releases",
                }
            )
    except Exception as exc:
        logger.info("Update check skipped (%s).", exc)

    return success_response(
        data={
            "current_version": current,
            "latest_version": current,
            "update_available": False,
            "release_url": release_url,
            "checked_source": "local",
        }
    )


_DESKTOP_OAUTH_STATES: dict[str, float] = {}
_DESKTOP_AUTH_RESULTS: dict[str, dict[str, Any]] = {}


def _issue_desktop_state() -> str:
    now = time.time()
    for k, exp in list(_DESKTOP_OAUTH_STATES.items()):
        if exp < now:
            _DESKTOP_OAUTH_STATES.pop(k, None)
    for k, entry in list(_DESKTOP_AUTH_RESULTS.items()):
        if float(entry.get("expires_at") or 0) < now:
            _DESKTOP_AUTH_RESULTS.pop(k, None)
    if len(_DESKTOP_OAUTH_STATES) >= 64:
        _DESKTOP_OAUTH_STATES.pop(next(iter(_DESKTOP_OAUTH_STATES)), None)
    state = secrets.token_urlsafe(24)
    _DESKTOP_OAUTH_STATES[state] = now + 600.0
    return state


def _consume_desktop_state(state: str) -> bool:
    exp = _DESKTOP_OAUTH_STATES.pop((state or "").strip(), None)
    return exp is not None and exp >= time.time()


def _issue_local_desktop_tokens(db: Session, local_user: Any) -> tuple[str, str, dict[str, Any]]:
    """Mint a local Desktop JWT + opaque RefreshToken row for the local SQLite mirror user."""
    from datetime import timedelta
    import uuid
    from auth import _hash_token, create_access_token, create_opaque_refresh_token
    from models import RefreshToken
    from utils import utcnow

    refresh_raw = create_opaque_refresh_token()
    rt = RefreshToken(
        user_id=local_user.id,
        family_id=str(uuid.uuid4()),
        token_hash=_hash_token(refresh_raw),
        expires_at=utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(rt)
    db.commit()
    db.refresh(local_user)
    access_token = create_access_token(local_user)
    user_payload = {
        "id": local_user.id,
        "email": local_user.email,
        "username": local_user.username,
        "role": local_user.role,
        "plan_tier": local_user.plan_tier,
        "is_test_user": bool(getattr(local_user, "is_test_user", False)),
    }
    return access_token, refresh_raw, user_payload


@router.get("/firebase-start")
def desktop_firebase_start(request: Request, open: int = 0):
    """Create a short-lived CSRF state and return Univo browser sign-in URL for Desktop loopback."""
    _require_desktop_mode()
    state = _issue_desktop_state()
    base = str(request.base_url).rstrip("/")
    callback_url = f"{base}/api/v1/desktop/firebase-callback"
    univo_base = (settings.UNIVO_APP_URL or "https://univosystems.vercel.app").rstrip("/")
    authorize_url = (
        f"{univo_base}/#/desktop-auth"
        f"?app=omnicore&callback={quote(callback_url, safe='')}&state={quote(state, safe='')}"
    )
    opened_browser = False
    if open == 1:
        try:
            opened_browser = bool(webbrowser.open(authorize_url, new=2))
        except Exception as exc:
            logger.warning("Failed to open default browser automatically: %s", exc)
            opened_browser = False
    return success_response(
        data={
            "state": state,
            "callback_url": callback_url,
            "authorize_url": authorize_url,
            "opened_browser": opened_browser,
        }
    )


@router.get("/firebase-poll")
def desktop_firebase_poll(state: str = ""):
    """One-time state-bound poll endpoint returning local desktop tokens after browser callback completes."""
    _require_desktop_mode()
    clean_state = (state or "").strip()
    if not clean_state:
        return success_response(data={"status": "pending"})

    entry = _DESKTOP_AUTH_RESULTS.get(clean_state)
    if entry and float(entry.get("expires_at") or 0) >= time.time():
        _DESKTOP_AUTH_RESULTS.pop(clean_state, None)
        return success_response(
            data={
                "status": "completed",
                "access_token": entry["access_token"],
                "refresh_token": entry["refresh_token"],
                "user": entry["user"],
                "cloud_connected": bool(entry.get("cloud_connected")),
            }
        )
    if entry:
        _DESKTOP_AUTH_RESULTS.pop(clean_state, None)
    return success_response(data={"status": "pending"})


@router.post("/firebase-callback")
def desktop_firebase_callback(
    id_token: str = Form(..., min_length=20, max_length=8192),
    state: str = Form(..., min_length=8, max_length=256),
    db: Session = Depends(get_db),
):
    """
    Browser loopback callback from Univo `/#/desktop-auth`.
    Validates one-time CSRF state, verifies Firebase token via OmniCore Cloud (or Firebase JWKS),
    persists local cloud_session.json, mirrors the account to local SQLite, and stages a
    one-time local JWT pair so OmniCore Desktop transitions straight into the authenticated dashboard.
    """
    remote = _require_desktop_mode()
    clean_state = (state or "").strip()
    if not _consume_desktop_state(clean_state):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid or expired desktop auth state.")

    cloud_data = None
    if remote:
        # Render free tier cold-boot can take up to ~20s; fall back locally if offline/asleep.
        cloud_data = try_cloud_auth("firebase", {"id_token": id_token}, timeout_s=22.0)

    if cloud_data is not None:
        c_user = cloud_data.get("user") or {}
        local_user = sync_cloud_user_to_local_db(
            db,
            email=c_user.get("email", ""),
            username=c_user.get("username", "univo_user"),
            cloud_user=c_user,
        )
        local_access, local_refresh, local_user_payload = _issue_local_desktop_tokens(db, local_user)
        cloud_connected = True
    else:
        from firebase_auth import upsert_firebase_user, verify_firebase_token
        identity = verify_firebase_token(id_token)
        local_user, _, _, _ = upsert_firebase_user(db, identity)
        db.commit()
        db.refresh(local_user)
        local_access, local_refresh, local_user_payload = _issue_local_desktop_tokens(db, local_user)
        save_cloud_session(
            {
                "remote_url": remote or "local",
                "user": local_user_payload,
            }
        )
        cloud_connected = False

    _DESKTOP_AUTH_RESULTS[clean_state] = {
        "access_token": local_access,
        "refresh_token": local_refresh,
        "user": local_user_payload,
        "cloud_connected": cloud_connected,
        "expires_at": time.time() + 300.0,
    }

    return HTMLResponse(
        content=(
            "<!doctype html><html><body style='font-family:system-ui;background:#0d0e11;color:#f5f5f5;"
            "display:grid;place-items:center;min-height:100vh;margin:0'>"
            "<div style='max-width:420px;padding:28px;border:1px solid #2b2d36;border-radius:16px;text-align:center'>"
            "<h2 style='margin:0 0 8px'>OmniCore Desktop Connected</h2>"
            "<p style='opacity:.8;margin:0'>You are signed in with Univo Firebase Identity. "
            "You can close this browser tab and return to OmniCore.</p>"
            "</div></body></html>"
        )
    )
