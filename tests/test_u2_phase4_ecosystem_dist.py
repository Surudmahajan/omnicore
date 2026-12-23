from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import httpx
import pytest

from config import settings
from database import Base, db_session, engine
from main import app
from rate_limit import limiter

BACKEND_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    from datasets import seed_datasets
    with db_session() as db:
        seed_datasets(db)
    limiter._storage.reset()
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _register(client):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": "eco@example.com", "username": "eco_dev", "password": "StrongPass!123"},
    )
    assert r.status_code == 200
    return r.json()["data"]


def test_least_privilege_api_key_scopes(client):
    u = _register(client)
    hdr_jwt = {"Authorization": f"Bearer {u['access_token']}"}

    # Invalid scope rejected
    bad = client.post(
        "/api/v1/auth/api-keys",
        json={"name": "Bad Scope", "scopes": ["admin:all"]},
        headers=hdr_jwt,
    )
    assert bad.status_code == 400

    # Key scoped ONLY to buildpilot:use
    r_bp = client.post(
        "/api/v1/auth/api-keys",
        json={"name": "BuildPilot Only", "scopes": ["buildpilot:use"]},
        headers=hdr_jwt,
    )
    assert r_bp.status_code == 200
    bp_key = r_bp.json()["data"]["api_key"]
    assert r_bp.json()["data"]["scopes"] == ["buildpilot:use"]

    # Allowed on BuildPilot, rejected (403) on dataset data & MCP
    assert client.post(
        "/api/v1/buildpilot/analyze",
        json={"input": "Build an earthquake tracker app"},
        headers={"Authorization": f"Bearer {bp_key}"},
    ).status_code == 200

    assert client.get(
        "/api/v1/datasets/world-countries/data",
        headers={"Authorization": f"Bearer {bp_key}"},
    ).status_code == 403

    assert client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": f"Bearer {bp_key}"},
    ).status_code == 403


def test_desktop_update_check_semver_and_offline_fallback(client):
    with patch.object(settings, "DESKTOP_MODE", False):
        assert client.get("/api/v1/desktop/update-check").status_code == 400

    with patch.object(settings, "DESKTOP_MODE", True):
        newer = MagicMock()
        newer.status_code = 200
        newer.json.return_value = {"tag_name": "v1.2.0", "html_url": "https://github.com/Surudmahajan/omnicore/releases/tag/v1.2.0"}
        with patch("desktop_bridge.httpx.get", return_value=newer):
            r = client.get("/api/v1/desktop/update-check")
            assert r.status_code == 200
            d = r.json()["data"]
            assert d["update_available"] is True
            assert d["latest_version"] == "1.2.0"

        same = MagicMock()
        same.status_code = 200
        same.json.return_value = {"tag_name": f"v{settings.APP_VERSION}"}
        with patch("desktop_bridge.httpx.get", return_value=same):
            r2 = client.get("/api/v1/desktop/update-check")
            assert r2.status_code == 200
            assert r2.json()["data"]["update_available"] is False

        with patch("desktop_bridge.httpx.get", side_effect=httpx.ConnectError("offline")):
            r3 = client.get("/api/v1/desktop/update-check")
            assert r3.status_code == 200
            assert r3.json()["data"]["checked_source"] == "local"


def test_windows_installer_and_mini_sdks_present_and_importable():
    iss = (BACKEND_DIR / "desktop" / "installer.iss").read_text(encoding="utf-8")
    assert "OmniCoreSetup" in iss and "omnicore.ico" in iss and "OmniCore.exe" in iss
    assert (BACKEND_DIR / "desktop" / "build_installer.ps1").exists()
    assert (BACKEND_DIR / "sdk" / "js" / "omnicore.mjs").exists()
    assert (BACKEND_DIR / "sdk" / "README.md").exists()

    sdk_py_dir = str(BACKEND_DIR / "sdk" / "python")
    if sdk_py_dir not in sys.path:
        sys.path.insert(0, sdk_py_dir)
    from omnicore_client import OmniCoreClient, OmniCoreError

    cli = OmniCoreClient(api_key="omni_test", base_url="http://127.0.0.1:9999/")
    assert cli.base_url == "http://127.0.0.1:9999"
    err = OmniCoreError(403, "Forbidden")
    assert err.status_code == 403
