import json
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from config import settings
from database import Base, db_session, engine
from main import app
from rate_limit import limiter
import url_extractor as ue


@pytest.fixture(autouse=True)
def reset_db(tmp_path, monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    from datasets import seed_datasets
    with db_session() as db:
        seed_datasets(db)
    limiter._storage.reset()
    cache_dir = tmp_path / "oc_ext_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "DATASET_STORAGE_PATH", str(cache_dir))
    yield
    Base.metadata.drop_all(bind=engine)


def _auth_header(client: TestClient, email: str, username: str) -> dict:
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": "StrongPassword!123"},
    )
    assert r.status_code == 200
    tok = r.json()["data"]["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_repeating_cards_and_sparse_json_do_not_dump_nav_or_crash():
    html = """
    <html><body>
      <nav><a href="/home">Home</a><a href="/pricing">Pricing</a><a href="/docs">Docs</a></nav>
      <main>
        <div class="grid">
          <div class="card"><h3>Widget Pro</h3><p>Compact desk sensor</p><span>$49.99</span><a href="/items/1">View</a></div>
          <div class="card"><h3>Widget Air</h3><p>Wireless air monitor</p><span>$79.00</span><a href="/items/2">View</a></div>
          <div class="card"><h3>Widget Max</h3><p>Industrial node</p><span>$149.00</span><a href="/items/3">View</a></div>
        </div>
      </main>
    </body></html>
    """.encode("utf-8")

    with patch("url_extractor.safe_fetch_public_surface", return_value=(html, "text/html")):
        with TestClient(app) as client:
            hdr = _auth_header(client, "ext@example.com", "extuser")
            res = client.post(
                "/api/v1/my-datasets/preview",
                json={"url": "https://example.com/catalog", "extract_mode": "auto"},
                headers=hdr,
            )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["extract_mode"] == "cards"
    assert data["record_count"] == 3
    assert data["sample_records"][0]["title"] == "Widget Pro"
    assert data["sample_records"][0]["value"] == "$49.99"

    # Sparse all-null column JSON must not raise IndexError in schema detection
    sparse_json = json.dumps({
        "items": [
            {"id": 1, "name": "alpha", "note": None},
            {"id": 2, "name": "beta", "note": None},
        ]
    }).encode("utf-8")
    with patch("url_extractor.safe_fetch_public_surface", return_value=(sparse_json, "application/json")):
        with TestClient(app) as client:
            hdr = _auth_header(client, "ext2@example.com", "extuser2")
            res2 = client.post(
                "/api/v1/my-datasets/preview",
                json={"url": "https://api.example.com/items", "extract_mode": "auto"},
                headers=hdr,
            )
    assert res2.status_code == 200, res2.text
    assert res2.json()["data"]["record_count"] == 2


def test_embedded_next_data_and_export_endpoints_with_tenant_isolation():
    next_html = """
    <html><body>
      <div id="__next"></div>
      <script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"releases":[
          {"version":"1.0.0","channel":"stable","downloads":1200},
          {"version":"1.1.0","channel":"stable","downloads":4500},
          {"version":"1.2.0","channel":"beta","downloads":800}
        ]}}}
      </script>
    </body></html>
    """.encode("utf-8")

    with patch("url_extractor.safe_fetch_public_surface", return_value=(next_html, "text/html")):
        with TestClient(app) as client:
            hdr_a = _auth_header(client, "ownera@example.com", "ownera")
            hdr_b = _auth_header(client, "ownerb@example.com", "ownerb")
            pub = client.post(
                "/api/v1/my-datasets/publish",
                json={"url": "https://example.com/releases", "name": "SDK Releases", "extract_mode": "auto"},
                headers=hdr_a,
            )
            assert pub.status_code == 200, pub.text
            assert pub.json()["data"]["extract_mode"] == "embedded_json"
            assert pub.json()["data"]["record_count"] == 3
            slug = pub.json()["data"]["slug"]

            exp_json = client.get(f"/api/v1/my-datasets/{slug}/export?format=json", headers=hdr_a)
            assert exp_json.status_code == 200
            assert "attachment" in (exp_json.headers.get("content-disposition") or "")
            parsed = json.loads(exp_json.text)
            assert len(parsed) == 3
            assert parsed[1]["version"] == "1.1.0"

            exp_csv = client.get(f"/api/v1/my-datasets/{slug}/export?format=csv", headers=hdr_a)
            assert exp_csv.status_code == 200
            assert "version,channel,downloads" in exp_csv.text

            # Cross-tenant isolation enforced strictly
            denied = client.get(f"/api/v1/my-datasets/{slug}/export?format=json", headers=hdr_b)
            assert denied.status_code == 404


def test_trafilatura_structured_article_fallback():
    article_html = """
    <html><head><title>Quantum Sensor Guide</title></head><body>
      <nav><a href="/about">About</a><a href="/blog">Blog</a></nav>
      <main><article>
        <h1>Quantum Sensor Guide</h1>
        <p>Quantum magnetometers measure pico-tesla magnetic fields without cryogenic cooling systems using optically pumped vapor cells.</p>
        <p>Field trials across three industrial sites demonstrated reliable detection across variable ambient temperatures in 2026.</p>
      </article></main>
    </body></html>
    """.encode("utf-8")
    with patch("url_extractor.safe_fetch_public_surface", return_value=(article_html, "text/html")):
        with TestClient(app) as client:
            hdr = _auth_header(client, "art@example.com", "artuser")
            r = client.post(
                "/api/v1/my-datasets/preview",
                json={"url": "https://example.com/guide", "extract_mode": "auto"},
                headers=hdr,
            )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["extract_mode"] == "article_json"
    assert d["record_count"] >= 2
    assert any("magnetometers" in str(rec).lower() for rec in d["sample_records"])
