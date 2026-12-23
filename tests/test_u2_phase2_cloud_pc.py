import json
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import httpx
import pytest

from config import settings
from database import Base, db_session, engine
import desktop_app
from main import app
from rate_limit import limiter


@pytest.fixture(autouse=True)
def reset_db(tmp_path, monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    from datasets import seed_datasets
    with db_session() as db:
        seed_datasets(db)
    limiter._storage.reset()

    cache_dir = tmp_path / "omnicore_pc" / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "DATASET_STORAGE_PATH", str(cache_dir))
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", None)
    monkeypatch.setattr(settings, "OPENROUTER_API_KEYS", None)
    monkeypatch.setattr(settings, "NVIDIA_API_KEY", None)
    monkeypatch.setattr(settings, "NVIDIA_API_KEYS", None)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_desktop_bridge_blocked_on_cloud(client):
    with patch.object(settings, "DESKTOP_MODE", False):
        assert client.get("/api/v1/desktop/cloud/status").status_code == 400
        assert client.post("/api/v1/desktop/cloud/login", json={"email": "a@b.com", "password": "Password!123"}).status_code == 400
        assert client.post("/api/v1/desktop/byok", json={"nvidia_api_key": "nvapi-123"}).status_code == 400


def test_cloud_login_mirror_sync_and_offline_fallback(client):
    with (
        patch.object(settings, "DESKTOP_MODE", True),
        patch.object(settings, "DESKTOP_REMOTE_API_URL", "https://cloud.omnicore.test"),
    ):
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "success": True,
            "data": {
                "access_token": "cloud-jwt-access-1",
                "refresh_token": "cloud-refresh-1",
                "user": {
                    "id": "cloud-u-1",
                    "email": "clouduser@example.com",
                    "username": "clouduser",
                    "role": "user",
                    "plan_tier": "pro",
                    "is_test_user": False,
                },
            },
        }

        with patch("desktop_bridge.httpx.post", return_value=fake_resp):
            r = client.post(
                "/api/v1/desktop/cloud/login",
                json={"email": "clouduser@example.com", "password": "StrongPassword!123"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["data"]["cloud_connected"] is True
            assert r.json()["data"]["cloud_user"]["plan_tier"] == "pro"

        # Health & status reflect cloud link
        assert client.get("/health").json()["cloud_connected"] is True
        st = client.get("/api/v1/desktop/cloud/status").json()["data"]
        assert st["cloud_connected"] is True
        assert st["cloud_user"]["email"] == "clouduser@example.com"

        # Offline fallback: even if cloud is unreachable, mirrored local account still logs in!
        with patch("desktop_bridge.httpx.post", side_effect=httpx.ConnectError("offline")):
            offline_login = client.post(
                "/api/v1/auth/login",
                json={"email": "clouduser@example.com", "password": "StrongPassword!123"},
            )
            assert offline_login.status_code == 200, offline_login.text
            assert offline_login.json()["data"]["user"]["plan_tier"] == "pro"


def test_cloud_buildpilot_delegation_token_refresh_and_api_keys(client):
    # First create a local user so we have a local JWT for calling BuildPilot
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "pc@example.com", "username": "pc_dev", "password": "StrongPassword!123"},
    )
    assert reg.status_code == 200
    local_hdr = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}

    with (
        patch.object(settings, "DESKTOP_MODE", True),
        patch.object(settings, "DESKTOP_REMOTE_API_URL", "https://cloud.omnicore.test"),
    ):
        import desktop_bridge
        desktop_bridge.save_cloud_session(
            {
                "remote_url": "https://cloud.omnicore.test",
                "access_token": "expired-cloud-jwt",
                "refresh_token": "cloud-rt-1",
                "user": {"email": "pc@example.com", "plan_tier": "pro"},
            }
        )

        call_log = []

        async def fake_request(self, method, url, **kwargs):
            call_log.append((method, url, kwargs.get("headers", {}).get("Authorization")))
            resp = MagicMock()
            if url.endswith("/buildpilot/analyze") and kwargs.get("headers", {}).get("Authorization") == "Bearer expired-cloud-jwt":
                resp.status_code = 401
                return resp
            if url.endswith("/buildpilot/analyze"):
                resp.status_code = 200
                resp.json.return_value = {
                    "success": True,
                    "data": {
                        "project_summary": "Cloud AI Blueprint",
                        "recommended_datasets": [{"slug": "pypi-top-packages", "reason": "Top PyPI data"}],
                        "architecture": {"steps": ["Fetch", "Serve"]},
                        "code_examples": {"python": "print('cloud')", "javascript": "console.log('cloud')", "typescript": "console.log('ts')"},
                    },
                }
                return resp
            if url.endswith("/auth/me"):
                resp.status_code = 200
                resp.json.return_value = {
                    "data": {
                        "plan_tier": "pro",
                        "api_keys": [{"id": "ck-1", "name": "Cloud Key", "key_prefix": "omni_abc"}],
                    }
                }
                return resp
            resp.status_code = 404
            return resp

        async def fake_post(self, url, **kwargs):
            call_log.append(("POST", url, None))
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "data": {
                    "access_token": "fresh-cloud-jwt",
                    "refresh_token": "cloud-rt-2",
                }
            }
            return resp

        with (
            patch.object(httpx.AsyncClient, "request", new=fake_request),
            patch.object(httpx.AsyncClient, "post", new=fake_post),
        ):
            bp = client.post(
                "/api/v1/buildpilot/analyze",
                json={"input": "Build a PyPI dependency analytics portal"},
                headers=local_hdr,
            )
            assert bp.status_code == 200, bp.text
            assert bp.json()["data"]["_source"] == "cloud_ai"
            assert desktop_bridge.get_cloud_session()["access_token"] == "fresh-cloud-jwt"

            keys = client.get("/api/v1/desktop/cloud/api-keys")
            assert keys.status_code == 200
            assert keys.json()["data"]["api_keys"][0]["id"] == "ck-1"

        assert any(c[1].endswith("/api/v1/auth/refresh") for c in call_log)


def test_desktop_byok_persists_without_exposing_raw_keys(client):
    with patch.object(settings, "DESKTOP_MODE", True):
        r_set = client.post(
            "/api/v1/desktop/byok",
            json={"nvidia_api_key": "nvapi-user-private-key-9999"},
        )
        assert r_set.status_code == 200
        assert r_set.json()["data"]["byok_configured"] == {"openrouter": False, "nvidia": True}
        assert "nvapi-user-private-key-9999" not in r_set.text
        assert settings.NVIDIA_API_KEY == "nvapi-user-private-key-9999"

        st = client.get("/api/v1/desktop/cloud/status").json()["data"]
        assert st["byok_configured"] == {"openrouter": False, "nvidia": True}
        assert "nvapi-user-private-key-9999" not in json.dumps(st)

        r_del = client.delete("/api/v1/desktop/byok")
        assert r_del.status_code == 200
        assert settings.NVIDIA_API_KEY is None


def test_desktop_launcher_sets_default_remote_api_url(tmp_path, monkeypatch):
    monkeypatch.delenv("DESKTOP_REMOTE_API_URL", raising=False)
    port = desktop_app.configure_desktop_environment(app_dir=tmp_path / "OmniCoreApp", port=51234)
    assert port == 51234
    import os
    assert os.environ["DESKTOP_REMOTE_API_URL"] == "https://omnicoreapi.onrender.com"
