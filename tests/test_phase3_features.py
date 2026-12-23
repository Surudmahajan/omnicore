import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from ai_router import AIProviderRouter
from config import settings
from database import Base, db_session, engine
from main import app
from models import CustomDataset, User
from rate_limit import limiter
from tests.test_phase2_storage_sync import MemoryStorageProvider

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


def _register(client, email="u1@example.com", username="user_one", role="user"):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": "StrongPass!123"},
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    if role == "admin":
        with db_session() as db:
            u = db.query(User).filter_by(id=data["user"]["id"]).first()
            u.role = "admin"
            db.commit()
        login_r = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "StrongPass!123"},
        )
        assert login_r.status_code == 200
        data["access_token"] = login_r.json()["data"]["access_token"]
    return data


# ── 1. Admin Panel & Strictly 1 Subscription-Exempt Test User ─────────────────

def test_admin_rbac_and_single_test_user_constraint(client):
    regular = _register(client, "user@example.com", "regular_user", role="user")
    second = _register(client, "user2@example.com", "second_user", role="user")
    admin = _register(client, "admin@example.com", "admin_user", role="admin")

    # Non-admin JWT -> 403; API key on admin route -> 401
    assert client.get("/api/v1/admin/overview", headers={"Authorization": f"Bearer {regular['access_token']}"}).status_code == 403
    assert client.get("/api/v1/admin/overview", headers={"Authorization": f"Bearer {admin['api_key']}"}).status_code == 401

    admin_hdr = {"Authorization": f"Bearer {admin['access_token']}"}
    ov = client.get("/api/v1/admin/overview", headers=admin_hdr)
    assert ov.status_code == 200
    assert ov.json()["data"]["users"]["total"] == 3

    # Assign 1st subscription-exempt test user
    u1_id = regular["user"]["id"]
    u2_id = second["user"]["id"]
    r1 = client.patch(f"/api/v1/admin/users/{u1_id}", json={"is_test_user": True}, headers=admin_hdr)
    assert r1.status_code == 200
    assert r1.json()["data"]["is_test_user"] is True
    assert r1.json()["data"]["is_subscription_exempt"] is True

    # Attempting to assign a 2nd test user without force_reassign -> 409 Conflict
    r2 = client.patch(f"/api/v1/admin/users/{u2_id}", json={"is_test_user": True}, headers=admin_hdr)
    assert r2.status_code == 409

    # DB partial unique index also blocks directly assigning two test users
    with pytest.raises(IntegrityError):
        with db_session() as db:
            db.query(User).filter_by(id=u2_id).update({"is_test_user": True})
            db.commit()

    # Force reassign transfers the single test user slot cleanly
    r3 = client.patch(
        f"/api/v1/admin/users/{u2_id}",
        json={"is_test_user": True, "force_reassign_test_user": True},
        headers=admin_hdr,
    )
    assert r3.status_code == 200
    assert r3.json()["data"]["is_test_user"] is True
    with db_session() as db:
        assert db.query(User).filter_by(is_test_user=True).count() == 1
        assert db.query(User).filter_by(id=u2_id).first().is_test_user is True


# ── 2. AIProviderRouter Multi-Key Rotation & NVIDIA Failover ──────────────────

@pytest.mark.anyio
async def test_ai_router_key_rotation_and_nvidia_failover(monkeypatch):
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", None)
    monkeypatch.setattr(settings, "OPENROUTER_API_KEYS", "or-bad-key-123456, or-rate-limited-987654")
    monkeypatch.setattr(settings, "NVIDIA_API_KEY", "nvapi-working-secret-key-0001")
    monkeypatch.setattr(settings, "NVIDIA_API_KEYS", None)
    monkeypatch.setattr(settings, "AI_PROVIDER_ORDER", "openrouter,nvidia")

    router = AIProviderRouter()
    called_urls = []

    async def fake_post(self, url, headers=None, json=None):
        called_urls.append((url, headers["Authorization"]))
        resp = MagicMock()
        if "openrouter" in url:
            resp.status_code = 429
            resp.raise_for_status.side_effect = RuntimeError("429")
            return resp
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        return resp

    with patch("httpx.AsyncClient.post", new=fake_post):
        result = await router.achat_with_meta([{"role": "user", "content": "hi"}])

    assert result["provider"] == "nvidia"
    assert len(called_urls) == 3
    status_data = router.status()
    assert "nvapi-working-secret-key-0001" not in json.dumps(status_data)
    assert status_data["providers"]["openrouter"]["keys"][0]["status"] == "cooldown"
    assert status_data["providers"]["nvidia"]["keys"][0]["status"] == "healthy"


# ── 3. BuildPilot v2 Streaming & TypeScript Output ────────────────────────────

def test_buildpilot_v2_and_sse_stream(client):
    reg = _register(client)
    hdr = {"Authorization": f"Bearer {reg['access_token']}"}

    r = client.post("/api/v1/buildpilot/analyze", json={"input": "Build a PyPI dependency CVE scanner dashboard"}, headers=hdr)
    assert r.status_code == 200
    bp = r.json()["data"]
    assert "typescript" in bp["code_examples"]
    assert bp["solution_pack"] == "oss-ecosystem-pack"

    rs = client.post("/api/v1/buildpilot/analyze/stream", json={"input": "Build a global GDP and inflation tracker"}, headers=hdr)
    assert rs.status_code == 200
    assert "text/event-stream" in rs.headers["content-type"]
    assert '"stage": "matching"' in rs.text
    assert '"stage": "complete"' in rs.text


# ── 4. URL-to-API Legal Surface Extractor & Quota / SSRF Shield ───────────────

def test_url_extractor_blocks_ssrf_robots_and_captcha(client):
    reg = _register(client)
    hdr = {"Authorization": f"Bearer {reg['access_token']}"}

    for bad_url in [
        "http://127.0.0.1:8000/health",
        "http://localhost:8000/api/v1/datasets",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "https://user:pass@example.com/data",
    ]:
        resp = client.post("/api/v1/my-datasets/preview", json={"url": bad_url}, headers=hdr)
        assert resp.status_code == 400, f"SSRF check failed for {bad_url}: {resp.text}"

    # CAPTCHA HTML refused cleanly
    with patch("url_extractor.safe_fetch_public_surface") as m_fetch:
        from url_extractor import ExtractionBlockedError
        m_fetch.side_effect = ExtractionBlockedError(status_code=422, detail="CAPTCHA blocked")
        r_cap = client.post("/api/v1/my-datasets/preview", json={"url": "https://example.org/gated"}, headers=hdr)
        assert r_cap.status_code == 422


def test_url_extractor_publish_tenant_isolation_and_quota_exemption(client, tmp_path):
    u1 = _register(client, "alice@example.com", "alice_dev")
    u2 = _register(client, "bob@example.com", "bob_dev")
    admin = _register(client, "boss@example.com", "boss_admin", role="admin")

    sample_html = (
        b"<html><body><table>"
        b"<tr><th>Framework</th><th>Language</th><th>Stars</th></tr>"
        b"<tr><td>FastAPI</td><td>Python</td><td>82000</td></tr>"
        b"<tr><td>React</td><td>JavaScript</td><td>230000</td></tr>"
        b"</table></body></html>"
    )

    mem_primary = MemoryStorageProvider("hf", configured=True)
    mem_secondary = MemoryStorageProvider("s3", configured=True)

    with (
        patch("url_extractor.safe_fetch_public_surface", return_value=(sample_html, "text/html")),
        patch("url_extractor.storage_manager._providers", {"hf": mem_primary, "s3": mem_secondary}),
        patch.object(settings, "FREE_CUSTOM_API_LIMIT", 1),
    ):
        # Preview works
        rp = client.post(
            "/api/v1/my-datasets/preview",
            json={"url": "https://example.org/frameworks"},
            headers={"Authorization": f"Bearer {u1['access_token']}"},
        )
        assert rp.status_code == 200
        assert rp.json()["data"]["extract_mode"] == "table"
        assert rp.json()["data"]["record_count"] == 2

        # Publish 1st custom API for Alice
        rpub = client.post(
            "/api/v1/my-datasets/publish",
            json={"url": "https://example.org/frameworks", "name": "Top Frameworks"},
            headers={"Authorization": f"Bearer {u1['access_token']}"},
        )
        assert rpub.status_code == 200
        slug = rpub.json()["data"]["slug"]

        # Alice can query her published API using her omni_ API key
        rdata = client.get(f"/api/v1/my-datasets/{slug}/data", headers={"Authorization": f"Bearer {u1['api_key']}"})
        assert rdata.status_code == 200
        assert rdata.json()["total"] == 2
        assert rdata.json()["data"][0]["framework"] == "FastAPI"

        # Tenant isolation: Bob cannot read Alice's custom API
        rbob = client.get(f"/api/v1/my-datasets/{slug}/data", headers={"Authorization": f"Bearer {u2['api_key']}"})
        assert rbob.status_code == 404

        # Free tier quota blocks Alice's 2nd custom API
        r2nd = client.post(
            "/api/v1/my-datasets/publish",
            json={"url": "https://example.org/other", "name": "Second API"},
            headers={"Authorization": f"Bearer {u1['access_token']}"},
        )
        assert r2nd.status_code == 403

        # Grant single test-user slot to Alice -> exemption unlocks 2nd custom API!
        client.patch(
            f"/api/v1/admin/users/{u1['user']['id']}",
            json={"is_test_user": True},
            headers={"Authorization": f"Bearer {admin['access_token']}"},
        )
        rexempt = client.post(
            "/api/v1/my-datasets/publish",
            json={"url": "https://example.org/other", "name": "Second API"},
            headers={"Authorization": f"Bearer {u1['access_token']}"},
        )
        assert rexempt.status_code == 200


# ── 5. OmniCore MCP Connector Tests ───────────────────────────────────────────

def test_mcp_http_tools_resources_and_config(client):
    reg = _register(client)
    api_hdr = {"Authorization": f"Bearer {reg['api_key']}"}
    jwt_hdr = {"Authorization": f"Bearer {reg['access_token']}"}

    # Unauthenticated /mcp rejected
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401

    # initialize
    r_init = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=api_hdr)
    assert r_init.status_code == 200
    assert r_init.json()["result"]["serverInfo"]["name"] == "omnicore-mcp"

    # tools/list
    r_tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=api_hdr)
    tool_names = [t["name"] for t in r_tools.json()["result"]["tools"]]
    assert "omnicore_search_datasets" in tool_names
    assert "omnicore_query_dataset" in tool_names
    assert "omnicore_buildpilot_recommend" in tool_names

    # tools/call search_datasets
    r_call = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "omnicore_search_datasets", "arguments": {"query": "earthquakes", "limit": 3}},
        },
        headers=api_hdr,
    )
    assert r_call.status_code == 200
    payload = json.loads(r_call.json()["result"]["content"][0]["text"])
    assert any(d["slug"] == "usgs-global-earthquakes" for d in payload["datasets"])

    # resources/read
    r_res = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "omnicore://datasets/pypi-top-packages"}},
        headers=api_hdr,
    )
    assert r_res.status_code == 200
    assert "pypi-top-packages" in r_res.json()["result"]["contents"][0]["text"]

    # Ready-to-copy MCP client configs
    rcfg = client.get("/api/v1/mcp/config", headers=jwt_hdr)
    assert rcfg.status_code == 200
    assert "omnicore" in rcfg.json()["data"]["remote_http"]["mcpServers"]
    assert "omnicore-local" in rcfg.json()["data"]["local_stdio"]["mcpServers"]
