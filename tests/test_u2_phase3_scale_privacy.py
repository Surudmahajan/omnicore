import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import httpx
import pandas as pd
import pyarrow.parquet as pq
import pytest

from config import settings
from connectors import get_connector
from database import Base, db_session, engine
import desktop_bridge
from main import app
from rate_limit import limiter
import storage as storage_mod
from tests.test_phase2_storage_sync import MemoryStorageProvider


@pytest.fixture(autouse=True)
def reset_db(tmp_path, monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    from datasets import seed_datasets
    with db_session() as db:
        seed_datasets(db)
    limiter._storage.reset()

    cache_dir = tmp_path / "omnicore_p3" / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "DATASET_STORAGE_PATH", str(cache_dir))
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _register(client, email="p3@example.com", username="p3_dev"):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": "StrongPass!123"},
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_authenticated_bundle_stream_and_desktop_private_pull(client, tmp_path):
    u = _register(client)
    hdr_key = {"Authorization": f"Bearer {u['api_key']}"}

    # Unauthenticated access rejected
    assert client.get("/api/v1/datasets/world-countries/bundle").status_code == 401

    # Upload a test Parquet to mocked private server storage
    mem = MemoryStorageProvider("hf", configured=True)
    df = pd.DataFrame([{"iso2": "IN", "name": "India"}, {"iso2": "JP", "name": "Japan"}])
    with patch.object(storage_mod.storage_manager, "_providers", {"hf": mem}):
        report = storage_mod.storage_manager.upload_dataset(
            df, "Geography", "world-countries", {"slug": "world-countries"}, version="1.0.0"
        )
        expected_sha = report["sha256"]

        resp = client.get("/api/v1/datasets/world-countries/bundle", headers=hdr_key)
        assert resp.status_code == 200
        assert resp.headers.get("x-omnicore-sha256") == expected_sha
        bundle_bytes = resp.content
        assert len(bundle_bytes) > 0

    # Desktop client WITHOUT HF/S3 keys downloads verified bundle via Cloud Bridge
    (storage_mod.storage_manager.cache_dir / "world-countries_1.0.0.parquet").unlink(missing_ok=True)
    with (
        patch.object(settings, "DESKTOP_MODE", True),
        patch.object(settings, "DESKTOP_REMOTE_API_URL", "https://cloud.omnicore.test"),
    ):
        desktop_bridge.save_cloud_session(
            {"remote_url": "https://cloud.omnicore.test", "access_token": "cloud-jwt-1", "refresh_token": "rt-1"}
        )

        mock_ok = MagicMock()
        mock_ok.status_code = 200
        mock_ok.content = bundle_bytes
        mock_ok.headers = {"x-omnicore-sha256": expected_sha}

        with patch.object(httpx.Client, "get", return_value=mock_ok):
            local = desktop_bridge.download_cloud_dataset_bundle("world-countries", "1.0.0", expected_sha)
            assert local is not None and Path(local).exists()
            table = pq.read_table(local)
            assert table.num_rows == 2

        # Tampered bundle is rejected by SHA-256 verification
        mock_bad = MagicMock()
        mock_bad.status_code = 200
        mock_bad.content = b"corrupted-parquet-bytes"
        mock_bad.headers = {"x-omnicore-sha256": expected_sha}
        with patch.object(httpx.Client, "get", return_value=mock_bad):
            assert desktop_bridge.download_cloud_dataset_bundle("world-countries", "1.0.0", expected_sha) is None


def test_phase3_six_new_connectors_normalize_cleanly():
    cisa = get_connector("cisa-kev")
    v_cisa, _ = cisa.validate([{"cveID": "CVE-2024-3094", "vendorProject": "XZ", "product": "XZ Utils", "knownRansomwareCampaignUse": "Unknown"}])
    n_cisa = cisa.normalize(v_cisa)
    assert n_cisa[0]["cve_id"] == "CVE-2024-3094"

    meteo = get_connector("open-meteo")
    n_meteo = meteo.normalize([{"city": "Mumbai", "country": "India", "latitude": 19.07, "longitude": 72.87, "temperature_c": 29.5, "humidity_pct": 65, "wind_speed_kmh": 12.0, "precipitation_mm": 0.0}])
    assert n_meteo[0]["city"] == "Mumbai" and n_meteo[0]["temperature_c"] == 29.5

    fx = get_connector("frankfurter-fx")
    n_fx = fx.normalize([{"base_currency": "USD", "quote_currency": "INR", "rate": 84.12, "rate_date": "2026-12-22"}])
    assert n_fx[0]["quote_currency"] == "INR" and n_fx[0]["rate"] == 84.12

    space = get_connector("space-launches")
    n_space = space.normalize([{"id": "l-1", "name": "Falcon 9", "launch_service_provider": {"name": "SpaceX"}, "rocket": {"configuration": {"name": "Falcon 9"}}, "status": {"abbrev": "Go"}, "net": "2026-12-30T00:00:00Z", "pad": {"name": "LC-39A", "location": {"country_code": "USA"}}, "mission": {"orbit": {"name": "LEO"}}}])
    assert n_space[0]["provider"] == "SpaceX" and n_space[0]["orbit"] == "LEO"

    fda = get_connector("openfda-recalls")
    n_fda = fda.normalize([{"recall_number": "D-0102-2026", "classification": "Class II", "status": "Ongoing", "recalling_firm": "Acme Pharma"}])
    assert n_fda[0]["recall_number"] == "D-0102-2026"

    epmc = get_connector("europepmc")
    n_epmc = epmc.normalize([{"pmid": "12345", "title": "AI in Oncology", "journalTitle": "Lancet", "pubYear": "2025", "citedByCount": 88, "isOpenAccess": "Y", "doi": "10.1/x"}])
    assert n_epmc[0]["pmid"] == "12345" and n_epmc[0]["cited_by_count"] == 88


def test_health_includes_uptime_and_storage_configured(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert "uptime_s" in body and isinstance(body["uptime_s"], (int, float))
    assert "storage_configured" in body and isinstance(body["storage_configured"], bool)
