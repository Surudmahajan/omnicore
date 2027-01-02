from unittest.mock import patch

from fastapi.testclient import TestClient
import jwt
import pytest

from config import settings
from database import Base, db_session, engine
from firebase_auth import FirebaseIdentity
from main import app
from models import APIKey, User
from rate_limit import limiter


@pytest.fixture(autouse=True)
def reset_db(tmp_path, monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    from datasets import seed_datasets
    with db_session() as db:
        seed_datasets(db)
    limiter._storage.reset()

    cache_dir = tmp_path / "oc_firebase_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "DATASET_STORAGE_PATH", str(cache_dir))
    monkeypatch.setattr(settings, "FIREBASE_PROJECT_ID", "univo-35cf7")
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_firebase_sign_in_provisions_user_sets_cookie_and_allows_me(client):
    ident = FirebaseIdentity(
        uid="fb_uid_001",
        email="surud@example.com",
        email_verified=True,
        name="Surud Mahajan",
        provider="google.com",
    )
    with patch("auth.verify_firebase_token", return_value=ident):
        r = client.post("/api/v1/auth/firebase", json={"id_token": "x" * 32})

    assert r.status_code == 200, r.text
    payload = r.json()["data"]
    assert payload["created_new"] is True
    assert payload["user"]["email"] == "surud@example.com"
    assert payload["user"]["firebase_uid"] == "fb_uid_001"
    assert payload["user"]["auth_provider"] == "google.com"
    assert payload["api_key"].startswith("omni_")
    assert payload["billing"]["effective_plan"] == "free"

    # HttpOnly cookie authenticates subsequent /auth/me & /billing/status calls
    assert "omnicore_session=" in (r.headers.get("set-cookie") or "")
    me = client.get("/api/v1/auth/me")
    assert me.status_code == 200, me.text
    assert me.json()["data"]["email"] == "surud@example.com"


def test_firebase_links_existing_verified_user_and_blocks_unverified(client):
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "existing@example.com", "username": "existing_dev", "password": "StrongPassword!123"},
    )
    assert reg.status_code == 200
    orig_id = reg.json()["data"]["user"]["id"]

    unverified = FirebaseIdentity(
        uid="fb_uid_bad",
        email="existing@example.com",
        email_verified=False,
        name="Attacker",
        provider="password",
    )
    with patch("auth.verify_firebase_token", return_value=unverified):
        r_bad = client.post("/api/v1/auth/univo-handoff", json={"id_token": "y" * 32})
    assert r_bad.status_code == 403

    verified = FirebaseIdentity(
        uid="fb_uid_good",
        email="existing@example.com",
        email_verified=True,
        name="Existing Dev",
        provider="google.com",
    )
    with patch("auth.verify_firebase_token", return_value=verified):
        r_ok = client.post("/api/v1/auth/univo-handoff", json={"id_token": "z" * 32})
    assert r_ok.status_code == 200
    assert r_ok.json()["data"]["created_new"] is False
    assert r_ok.json()["data"]["user"]["id"] == orig_id


def test_direct_firebase_bearer_rs256_works_without_handoff_step(client):
    import base64, json
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "kid": "1"}).encode()).rstrip(b"=").decode()
    pld = base64.urlsafe_b64encode(json.dumps({"sub": "fb_uid_direct"}).encode()).rstrip(b"=").decode()
    fake_rs256 = f"{hdr}.{pld}.sig"
    ident = FirebaseIdentity(
        uid="fb_uid_direct",
        email="direct@example.com",
        email_verified=True,
        name="Direct User",
        provider="google.com",
    )
    with patch("auth.verify_firebase_token", return_value=ident):
        r = client.get("/api/v1/billing/status", headers={"Authorization": f"Bearer {fake_rs256}"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["effective_plan"] == "free"


def test_desktop_firebase_loopback_enforces_state_and_syncs_user(client):
    with (
        patch.object(settings, "DESKTOP_MODE", True),
        patch.object(settings, "DESKTOP_REMOTE_API_URL", "https://cloud.omnicore.test"),
    ):
        start = client.get("/api/v1/desktop/firebase-start")
        assert start.status_code == 200
        state = start.json()["data"]["state"]
        assert "desktop-auth" in start.json()["data"]["authorize_url"]

        bad_cb = client.post("/api/v1/desktop/firebase-callback", data={"id_token": "t" * 32, "state": "wrong_state_value"})
        assert bad_cb.status_code == 403

        fake_cloud = patch(
            "desktop_bridge.try_cloud_auth",
            return_value={
                "access_token": "cloud-tok",
                "refresh_token": "cloud-ref",
                "user": {"id": "c1", "email": "deskfb@example.com", "username": "deskfb", "role": "user", "plan_tier": "pro"},
            },
        )
        with fake_cloud:
            ok_cb = client.post("/api/v1/desktop/firebase-callback", data={"id_token": "t" * 32, "state": state})
        assert ok_cb.status_code == 200
        assert "OmniCore Desktop Connected" in ok_cb.text
        poll = client.get("/api/v1/desktop/firebase-poll", params={"state": state})
        assert poll.status_code == 200
        pdata = poll.json()["data"]
        assert pdata["status"] == "completed"
        assert pdata["access_token"]
        assert pdata["user"]["email"] == "deskfb@example.com"
        me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {pdata['access_token']}"})
        assert me.status_code == 200
        # One-time poll consumption
        poll2 = client.get("/api/v1/desktop/firebase-poll", params={"state": state})
        assert poll2.json()["data"]["status"] == "pending"
        with db_session() as db:
            u = db.query(User).filter_by(email="deskfb@example.com").first()
            assert u is not None
            assert u.plan_tier == "pro"
