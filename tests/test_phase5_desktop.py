from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from config import settings
from database import Base, db_session, engine
import desktop_app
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
        json={"email": "desk@example.com", "username": "desk_user", "password": "StrongPass!123"},
    )
    assert r.status_code == 200
    return r.json()["data"]


def test_desktop_dynamic_extractor_blocked_on_cloud_and_enabled_on_desktop(client, monkeypatch):
    reg = _register(client)
    hdr = {"Authorization": f"Bearer {reg['access_token']}"}

    # On Cloud (DESKTOP_MODE=False), desktop_dynamic is refused explicitly
    monkeypatch.setattr(settings, "DESKTOP_MODE", False)
    caps_cloud = client.get("/api/v1/my-datasets/capabilities")
    assert caps_cloud.status_code == 200
    assert caps_cloud.json()["data"]["desktop_mode"] is False
    assert "desktop_dynamic" not in caps_cloud.json()["data"]["supported_modes"]

    r_cloud = client.post(
        "/api/v1/my-datasets/preview",
        json={"url": "https://example.org/spa", "extract_mode": "desktop_dynamic"},
        headers=hdr,
    )
    assert r_cloud.status_code == 400
    assert "PC Desktop App" in r_cloud.json()["detail"]

    # On Desktop App (DESKTOP_MODE=True), desktop_dynamic unlocks with full SSRF + CAPTCHA guardrails
    monkeypatch.setattr(settings, "DESKTOP_MODE", True)
    caps_desk = client.get("/api/v1/my-datasets/capabilities")
    assert caps_desk.json()["data"]["desktop_mode"] is True
    assert "desktop_dynamic" in caps_desk.json()["data"]["supported_modes"]
    assert client.get("/health").json()["desktop_mode"] is True

    # SSRF still blocks internal IPs even in desktop_dynamic mode
    r_ssrf = client.post(
        "/api/v1/my-datasets/preview",
        json={"url": "http://127.0.0.1:8000/health", "extract_mode": "desktop_dynamic"},
        headers=hdr,
    )
    assert r_ssrf.status_code == 400

    # CAPTCHA rendered DOM still refused cleanly
    with (
        patch("url_extractor.validate_public_http_url", return_value="https://example.org/challenge"),
        patch("url_extractor._check_robots_txt", return_value=None),
        patch("url_extractor._render_dynamic_dom", return_value="<html><body>Please verify you are human cf-turnstile</body></html>"),
    ):
        r_cap = client.post(
            "/api/v1/my-datasets/preview",
            json={"url": "https://example.org/challenge", "extract_mode": "desktop_dynamic"},
            headers=hdr,
        )
        assert r_cap.status_code == 422

    # Clean public SPA DOM extracts structured table rows cleanly
    spa_dom = (
        "<html><body><div id='root'><table>"
        "<tr><th>Model</th><th>Score</th></tr>"
        "<tr><td>Nemotron</td><td>94.2</td></tr>"
        "<tr><td>Llama-3.3</td><td>92.8</td></tr>"
        "</table></div></body></html>"
    )
    with (
        patch("url_extractor.validate_public_http_url", return_value="https://example.org/spa"),
        patch("url_extractor._check_robots_txt", return_value=None),
        patch("url_extractor._render_dynamic_dom", return_value=spa_dom),
    ):
        r_ok = client.post(
            "/api/v1/my-datasets/preview",
            json={"url": "https://example.org/spa", "extract_mode": "desktop_dynamic"},
            headers=hdr,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["data"]["record_count"] == 2
        assert r_ok.json()["data"]["sample_records"][0]["model"] == "Nemotron"


def test_desktop_launcher_environment_and_bundle_spec_security(tmp_path, monkeypatch):
    # Ensure developer secrets aren't leaked and per-PC secret + isolated paths are created
    saved_env = dict(desktop_app.os.environ)
    try:
        desktop_app.os.environ["DATABASE_URL"] = "postgresql://leaked:password@neon/db"
        port = desktop_app.configure_desktop_environment(app_dir=tmp_path / "OmniCoreData")
        assert port > 0
        assert "DATABASE_URL" not in desktop_app.os.environ
        assert desktop_app.os.environ["DESKTOP_MODE"] == "true"
        assert desktop_app.os.environ["ENVIRONMENT"] == "desktop"
        assert len(desktop_app.os.environ["JWT_SECRET"]) >= 32
        assert (tmp_path / "OmniCoreData" / "desktop_secret.key").exists()
        assert (tmp_path / "OmniCoreData" / "database").exists()
        assert (tmp_path / "OmniCoreData" / "cache").exists()
    finally:
        desktop_app.os.environ.clear()
        desktop_app.os.environ.update(saved_env)

    # Verify icon asset + PyInstaller spec exclusions
    assert (BACKEND_DIR / "desktop" / "omnicore.ico").exists()
    spec_text = (BACKEND_DIR / "desktop" / "OmniCore.spec").read_text(encoding="utf-8")
    datas_section = spec_text.split("datas = [", 1)[1].split("]", 1)[0]
    assert '".env"' not in spec_text
    assert ".env" not in datas_section
    assert ".db" not in datas_section
    assert 'excludes=["pytest", "tests"]' in spec_text
