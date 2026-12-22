import os
import sys
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
from fastapi.testclient import TestClient

# Configure isolated test environment BEFORE importing app modules
BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

os.environ["ENVIRONMENT"] = "development"
os.environ["JWT_SECRET"] = "test-secret-key-minimum-32-characters-long-12345"
os.environ["DATABASE_URL"] = f"sqlite:///{(BACKEND_DIR / 'tests' / 'test_omnicore.db').as_posix()}"
os.environ["DATABASE_PATH"] = (BACKEND_DIR / "tests" / "test_omnicore.db").as_posix()
os.environ["DATASET_STORAGE_PATH"] = (BACKEND_DIR / "tests" / "test_cache").as_posix()
os.environ["DISABLE_SCHEDULER"] = "true"
os.environ["HF_TOKEN"] = ""
os.environ["OPENROUTER_API_KEY"] = ""
os.environ["RATE_LIMIT_ENABLED"] = "true"

from config import Settings  # noqa: E402
from database import Base, db_session, engine  # noqa: E402
from main import app  # noqa: E402
from models import APIKey, AuditEvent, Dataset, RefreshToken, SavedDataset, User  # noqa: E402
from rate_limit import limiter  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    test_db = BACKEND_DIR / "tests" / "test_omnicore.db"
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    from datasets import seed_datasets
    with db_session() as db:
        seed_datasets(db)
    # Reset slowapi in-memory counters between tests
    limiter._storage.reset()
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _register_user(client, email="user1@example.com", username="user_one", password="StrongPass!123"):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": password},
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


# ── 1. Production Secret Validation ──────────────────────────────────────────

def test_production_rejects_default_or_short_jwt_secret():
    with pytest.raises(ValueError):
        Settings(ENVIRONMENT="production", JWT_SECRET="change-me-in-production-minimum-256-bit-random-secret")
    with pytest.raises(ValueError):
        Settings(ENVIRONMENT="production", JWT_SECRET="too-short")
    ok = Settings(ENVIRONMENT="production", JWT_SECRET="x" * 40)
    assert ok.is_production is True


# ── 2. Path Traversal & Static Hardening ──────────────────────────────────────

@pytest.mark.parametrize(
    "malicious_path",
    [
        "/%2e%2e/config.py",
        "/..%2fconfig.py",
        "/../config.py",
        "//etc/passwd",
        "/%2e%2e%2fmain.py",
        "/static/..%2fconfig.py",
        "/config.py",
    ],
)
def test_path_traversal_blocked(client, malicious_path):
    resp = client.get(malicious_path)
    assert "JWT_SECRET" not in resp.text
    assert "Settings(" not in resp.text
    assert "root:" not in resp.text
    assert resp.status_code in (200, 404)
    if resp.status_code == 200:
        assert "<!doctype html>" in resp.text.lower()


def test_no_source_maps_in_static_folder():
    static_dir = BACKEND_DIR / "static"
    maps = list(static_dir.rglob("*.map"))
    assert maps == [], f"Source maps must not be present in static/: {maps}"


def test_security_headers_and_request_id(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert "x-request-id" in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert "x-xss-protection" not in r.headers
    csp = r.headers.get("content-security-policy", "")
    assert "connect-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "object-src 'none'" in csp


def test_body_size_limit_rejected(client):
    oversized = "a" * (1_048_576 + 100)
    r = client.post(
        "/api/v1/auth/login",
        content=f'{{"email":"a@b.com","password":"{oversized}"}}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 413


# ── 3. Authentication, Collision, Reuse, Enumeration & Lockout ───────────────

def test_same_second_logins_do_not_collide(client):
    _register_user(client)
    tokens = set()
    for _ in range(3):
        r = client.post("/api/v1/auth/login", json={"email": "user1@example.com", "password": "StrongPass!123"})
        assert r.status_code == 200
        tokens.add(r.json()["data"]["refresh_token"])
    assert len(tokens) == 3


def test_refresh_token_reuse_revokes_family(client):
    reg = _register_user(client)
    rt1 = reg["refresh_token"]

    # First refresh rotates rt1 -> rt2
    r1 = client.post("/api/v1/auth/refresh", json={"refresh_token": rt1})
    assert r1.status_code == 200
    rt2 = r1.json()["data"]["refresh_token"]

    # Reusing rt1 must fail AND revoke the entire family (including rt2!)
    r_reuse = client.post("/api/v1/auth/refresh", json={"refresh_token": rt1})
    assert r_reuse.status_code == 401

    r_after = client.post("/api/v1/auth/refresh", json={"refresh_token": rt2})
    assert r_after.status_code == 401


def test_logout_all_invalidates_access_tokens(client):
    reg = _register_user(client)
    jwt_token = reg["access_token"]
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {jwt_token}"}).status_code == 200

    r_out = client.post("/api/v1/auth/logout-all", headers={"Authorization": f"Bearer {jwt_token}"})
    assert r_out.status_code == 200

    # Old access JWT must now be rejected due to token_version bump
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {jwt_token}"}).status_code == 401


def test_register_no_enumeration_and_no_password_backend_leak(client):
    reg = _register_user(client)
    assert "password_backend" not in reg

    # Duplicate email and duplicate username return the exact same generic detail
    r_dup_email = client.post("/api/v1/auth/register", json={"email": "user1@example.com", "username": "other_user", "password": "StrongPass!123"})
    r_dup_user = client.post("/api/v1/auth/register", json={"email": "other@example.com", "username": "user_one", "password": "StrongPass!123"})
    assert r_dup_email.status_code == 409
    assert r_dup_user.status_code == 409
    assert r_dup_email.json()["detail"] == r_dup_user.json()["detail"]


def test_password_max_length_enforced(client):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": "long@example.com", "username": "longuser", "password": "A1!" + ("a" * 130)},
    )
    assert r.status_code == 422


def test_account_lockout_and_rate_limit(client):
    _register_user(client)
    # 5 failed logins should lock the account (and/or trigger rate limit)
    codes = []
    for _ in range(6):
        r = client.post("/api/v1/auth/login", json={"email": "user1@example.com", "password": "WrongPassword!1"})
        codes.append(r.status_code)
    assert 401 in codes
    assert 429 in codes


def test_api_key_cannot_manage_keys_or_access_account_routes(client):
    reg = _register_user(client)
    api_key = reg["api_key"]
    headers = {"Authorization": f"Bearer {api_key}"}

    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    assert client.post("/api/v1/auth/api-keys", json={"name": "Second"}, headers=headers).status_code == 401
    assert client.post("/api/v1/auth/logout-all", headers=headers).status_code == 401
    assert client.get("/api/v1/dashboard/", headers=headers).status_code == 401


def test_invalid_optional_token_returns_401(client):
    r = client.get("/api/v1/datasets/world-countries", headers={"Authorization": "Bearer invalid.jwt.token"})
    assert r.status_code == 401


# ── 4. RBAC & Privileged Endpoints ───────────────────────────────────────────

def test_sync_requires_admin_role(client):
    reg = _register_user(client)
    user_jwt = reg["access_token"]
    assert client.post("/api/v1/sync/world-countries", headers={"Authorization": f"Bearer {user_jwt}"}).status_code == 403
    assert client.get("/api/v1/sync/", headers={"Authorization": f"Bearer {user_jwt}"}).status_code == 403


def test_buildpilot_requires_auth_and_word_boundary_match(client):
    assert client.post("/api/v1/buildpilot/analyze", json={"input": "I said build a html page"}).status_code == 401

    reg = _register_user(client)
    r = client.post(
        "/api/v1/buildpilot/analyze",
        json={"input": "I said build a html page"},
        headers={"Authorization": f"Bearer {reg['access_token']}"},
    )
    assert r.status_code == 200
    # "said" must NOT match "ai", and "html" must NOT match "ml"
    assert r.json()["data"]["solution_pack"] is None


# ── 5. Console Proxy, Catalog Endpoints & Error Sanitization ─────────────────

def test_console_proxy_blocks_traversal_and_executes_in_process(client):
    reg = _register_user(client)
    api_key = reg["api_key"]

    r_bad = client.post(
        "/api/v1/console/execute",
        json={"endpoint": "/api/v1/../../health", "method": "GET", "api_key": api_key},
    )
    assert r_bad.status_code == 400

    r_ok = client.post(
        "/api/v1/console/execute",
        json={"endpoint": "/api/v1/datasets", "method": "GET", "api_key": api_key},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["data"]["status_code"] == 200


def test_catalog_endpoints_and_error_sanitization(client):
    r_ds = client.get("/api/v1/datasets/world-countries")
    assert r_ds.status_code == 200
    assert r_ds.json()["data"]["endpoint"] == "/api/v1/datasets/world-countries/data"
    assert r_ds.json()["data"]["provenance"]["integrity_hash"] is None

    # Corrupt cached parquet file must NOT leak exception details or file paths
    reg = _register_user(client)
    bad_file = BACKEND_DIR / "tests" / "test_cache" / "bad.parquet"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("not a parquet file")

    with patch("hf_storage.hf_storage.download_dataset", return_value=str(bad_file)):
        r_err = client.get(
            "/api/v1/datasets/world-countries/data",
            headers={"Authorization": f"Bearer {reg['access_token']}"},
        )
    assert r_err.status_code == 500
    assert "bad.parquet" not in r_err.text
    assert r_err.json()["detail"] == "Error reading dataset cache."


def test_dashboard_saved_datasets_count_not_capped_at_10(client):
    reg = _register_user(client)
    headers = {"Authorization": f"Bearer {reg['access_token']}"}
    slugs = [d["slug"] for d in client.get("/api/v1/datasets?page_size=15").json()["data"][:12]]
    for slug in slugs:
        assert client.post(f"/api/v1/datasets/{slug}/save", headers=headers).status_code == 200

    dash = client.get("/api/v1/dashboard", headers=headers)
    assert dash.status_code == 200
    assert dash.json()["data"]["stats"]["saved_datasets"] == 12
    assert len(dash.json()["data"]["saved_datasets"]) == 10


# ── 6. Connector Bug Fixes ───────────────────────────────────────────────────

def test_connector_fixes():
    from connectors import CONNECTOR_MAP, HuggingFaceConnector
    from healthcare_connectors import WorldBankHealthConnector
    from sports_connectors import SportsConnector

    assert CONNECTOR_MAP["worldbank"] is not WorldBankHealthConnector
    assert CONNECTOR_MAP["worldbank-health"] is WorldBankHealthConnector
    assert WorldBankHealthConnector.BASE_URL.startswith("https://")

    hf = HuggingFaceConnector()
    norm = hf.normalize([{"id": "org/model", "cardData": {"task_categories": []}, "tags": []}])
    assert norm[0]["task"] == ""

    with patch("sports_connectors.httpx.Client") as mock_client:
        mock_resp = mock_client.return_value.__enter__.return_value.get.return_value
        mock_resp.text = "col1,col2\n1.5,\n2.0,3.5\n"
        mock_resp.raise_for_status.return_value = None
        sc = SportsConnector("test", "Test", "https://example.com/data.csv")
        rows = sc.download()
        assert rows[0]["col2"] is None
