import hashlib
import hmac
import json
import sqlite3
import time
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pandas as pd
import pytest

from config import settings
from database import Base, db_session, engine
from main import app
from models import BillingWebhookEvent, Subscription, UsageCounter, User
from rate_limit import limiter
from tests.test_phase2_storage_sync import MemoryStorageProvider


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


def _register(client, email="u2@example.com", username="u2_user"):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": "StrongPass!123"},
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_plans_status_and_api_quotas_enforced(client):
    plans = client.get("/api/v1/billing/plans")
    assert plans.status_code == 200
    assert set(plans.json()["data"]["plans"].keys()) == {"free", "pro", "enterprise"}

    u = _register(client)
    uid = u["user"]["id"]
    hdr_jwt = {"Authorization": f"Bearer {u['access_token']}"}
    hdr_key = {"Authorization": f"Bearer {u['api_key']}"}

    # Free user cannot request page_size=100 on /data
    with patch.object(settings, "FREE_MONTHLY_API_CALLS", 2):
        r_big = client.get("/api/v1/datasets/world-countries/data?page=1&page_size=100", headers=hdr_key)
        assert r_big.status_code == 403

        # Mock storage so /data succeeds cleanly twice then hits monthly quota (limit=2)
        mem = MemoryStorageProvider("hf", configured=True)
        df = pd.DataFrame([{"iso2": "IN", "name": "India"}, {"iso2": "US", "name": "USA"}])
        import storage as storage_mod
        with patch.object(storage_mod.storage_manager, "_providers", {"hf": mem}):
            storage_mod.storage_manager.upload_dataset(df, "Geography", "world-countries", {"slug": "world-countries"}, version="1.0.0")

            r1 = client.get("/api/v1/datasets/world-countries/data?page=1&page_size=2", headers=hdr_key)
            assert r1.status_code == 200
            r2 = client.get("/api/v1/datasets/world-countries/data?page=1&page_size=2", headers=hdr_key)
            assert r2.status_code == 200
            r3 = client.get("/api/v1/datasets/world-countries/data?page=1&page_size=2", headers=hdr_key)
            assert r3.status_code == 429

            # Billing status reflects 2/2 monthly API calls
            st = client.get("/api/v1/billing/status", headers=hdr_jwt).json()["data"]
            assert st["usage"]["api_calls_month"] == 2
            assert st["limits"]["monthly_api_calls"] == 2

            # Upgrading to pro unlocks higher quota and page_size=100
            with db_session() as db:
                db.query(User).filter_by(id=uid).update({User.plan_tier: "pro"})
                db.commit()

            r_pro = client.get("/api/v1/datasets/world-countries/data?page=1&page_size=100", headers=hdr_key)
            assert r_pro.status_code == 200


def test_buildpilot_quota_api_key_limit_and_test_user_exemption(client):
    u_free = _register(client, "free@example.com", "free_dev")
    u_exempt = _register(client, "exempt@example.com", "exempt_dev")
    with db_session() as db:
        db.query(User).filter_by(id=u_exempt["user"]["id"]).update({User.is_test_user: True, User.plan_tier: "exempt"})
        db.commit()

    hdr_free = {"Authorization": f"Bearer {u_free['access_token']}"}
    hdr_exempt = {"Authorization": f"Bearer {u_exempt['access_token']}"}

    # BuildPilot daily limit
    with patch.object(settings, "FREE_DAILY_BUILDPILOT_CALLS", 2):
        assert client.post("/api/v1/buildpilot/analyze", json={"input": "Build a weather app"}, headers=hdr_free).status_code == 200
        assert client.post("/api/v1/buildpilot/analyze/stream", json={"input": "Build a hospital app"}, headers=hdr_free).status_code == 200
        blocked = client.post("/api/v1/buildpilot/analyze", json={"input": "Build another app"}, headers=hdr_free)
        assert blocked.status_code == 429

        # Exempt single test user is never blocked even past free cap
        for i in range(4):
            ok = client.post("/api/v1/buildpilot/analyze", json={"input": f"Build test app {i}"}, headers=hdr_exempt)
            assert ok.status_code == 200

    # Free user starts with 1 key; max_api_keys=3 allows 2 more, blocks 4th
    assert client.post("/api/v1/auth/api-keys", json={"name": "K2"}, headers=hdr_free).status_code == 200
    assert client.post("/api/v1/auth/api-keys", json={"name": "K3"}, headers=hdr_free).status_code == 200
    assert client.post("/api/v1/auth/api-keys", json={"name": "K4"}, headers=hdr_free).status_code == 400


def test_stripe_and_razorpay_webhooks_signature_idempotency_and_checkout_guards(client):
    u = _register(client, "payer@example.com", "payer_dev")
    uid = u["user"]["id"]
    hdr = {"Authorization": f"Bearer {u['access_token']}"}

    # Unconfigured checkout -> 503
    assert client.post("/api/v1/billing/checkout", json={"plan_tier": "pro"}, headers=hdr).status_code == 503

    # Open redirect blocked even when configured
    with (
        patch.object(settings, "BILLING_PROVIDER", "stripe"),
        patch.object(settings, "STRIPE_SECRET_KEY", "sk_test_123"),
        patch.object(settings, "STRIPE_PRICE_PRO", "price_pro_123"),
    ):
        bad_redir = client.post(
            "/api/v1/billing/checkout",
            json={"plan_tier": "pro", "success_url": "https://evil.example/phish"},
            headers=hdr,
        )
        assert bad_redir.status_code == 400

    # ── Stripe signed webhook verification, replay tolerance & idempotency ─────
    stripe_secret = "whsec_test_stripe_secret_value"
    payload = json.dumps({
        "id": "evt_stripe_001",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "object": "checkout.session",
                "client_reference_id": uid,
                "subscription": "sub_stripe_001",
                "customer": "cus_stripe_001",
                "metadata": {"user_id": uid, "plan_tier": "pro"},
            }
        },
    }).encode("utf-8")

    with patch.object(settings, "STRIPE_WEBHOOK_SECRET", stripe_secret):
        # Bad signature rejected
        bad_sig = client.post(
            "/api/v1/billing/webhooks/stripe",
            content=payload,
            headers={"stripe-signature": f"t={int(time.time())},v1=deadbeef"},
        )
        assert bad_sig.status_code == 401

        # Stale timestamp rejected (> 300s)
        old_ts = int(time.time()) - 900
        old_sig = hmac.new(stripe_secret.encode(), f"{old_ts}.".encode() + payload, hashlib.sha256).hexdigest()
        stale = client.post(
            "/api/v1/billing/webhooks/stripe",
            content=payload,
            headers={"stripe-signature": f"t={old_ts},v1={old_sig}"},
        )
        assert stale.status_code == 400

        # Valid signed event upgrades user -> pro
        now_ts = int(time.time())
        good_sig = hmac.new(stripe_secret.encode(), f"{now_ts}.".encode() + payload, hashlib.sha256).hexdigest()
        ok = client.post(
            "/api/v1/billing/webhooks/stripe",
            content=payload,
            headers={"stripe-signature": f"t={now_ts},v1={good_sig}"},
        )
        assert ok.status_code == 200
        assert ok.json()["plan_tier"] == "pro"
        assert ok.json()["duplicate"] is False

        # Replayed event_id is idempotent
        dup = client.post(
            "/api/v1/billing/webhooks/stripe",
            content=payload,
            headers={"stripe-signature": f"t={now_ts},v1={good_sig}"},
        )
        assert dup.status_code == 200
        assert dup.json()["duplicate"] is True

    # ── Razorpay signed webhook upgrade & test-user downgrade protection ───────
    rzp_secret = "rzp_webhook_secret_123"
    rzp_cancel = json.dumps({
        "event": "subscription.cancelled",
        "payload": {
            "subscription": {
                "entity": {
                    "id": "sub_rzp_001",
                    "notes": {"user_id": uid, "plan_tier": "pro"},
                }
            }
        },
    }).encode("utf-8")
    rzp_sig = hmac.new(rzp_secret.encode(), rzp_cancel, hashlib.sha256).hexdigest()

    with patch.object(settings, "RAZORPAY_WEBHOOK_SECRET", rzp_secret):
        # Bad signature -> 401
        assert client.post(
            "/api/v1/billing/webhooks/razorpay",
            content=rzp_cancel,
            headers={"x-razorpay-signature": "wrong"},
        ).status_code == 401

        # Cancel downgrades normal pro user back to free
        res = client.post(
            "/api/v1/billing/webhooks/razorpay",
            content=rzp_cancel,
            headers={"x-razorpay-signature": rzp_sig, "x-razorpay-event-id": "evt_rzp_cancel_1"},
        )
        assert res.status_code == 200
        assert res.json()["plan_tier"] == "free"

        # Single test user is NEVER downgraded by external webhooks
        with db_session() as db:
            db.query(User).filter_by(id=uid).update({User.is_test_user: True, User.plan_tier: "exempt"})
            db.commit()
        res_exempt = client.post(
            "/api/v1/billing/webhooks/razorpay",
            content=rzp_cancel,
            headers={"x-razorpay-signature": rzp_sig, "x-razorpay-event-id": "evt_rzp_cancel_2"},
        )
        assert res_exempt.status_code == 200
        assert res_exempt.json()["plan_tier"] == "exempt"


def test_alembic_0004_creates_billing_tables(tmp_path, monkeypatch):
    from pathlib import Path
    db_file = tmp_path / "u2_mig.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(settings, "DATABASE_PATH", str(db_file))
    monkeypatch.setattr(settings, "DATABASE_URL", None)

    backend_dir = Path(__file__).resolve().parent.parent
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    command.upgrade(cfg, "head")

    conn = sqlite3.connect(db_file)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    conn.close()
    assert {"usage_counters", "subscriptions", "billing_webhook_events"}.issubset(tables)
