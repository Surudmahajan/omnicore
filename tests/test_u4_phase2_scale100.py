from unittest.mock import patch

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from connectors import CONNECTOR_MAP, get_connector
from database import Base, db_session, engine
from datasets import DATASET_CATALOG, DOMAIN_FILTERS, SOLUTION_PACKS, seed_datasets
from main import app
from rate_limit import limiter
import storage as storage_mod
from tests.test_phase2_storage_sync import MemoryStorageProvider


@pytest.fixture(autouse=True)
def reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with db_session() as db:
        seed_datasets(db)
    limiter._storage.reset()
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_100_datasets_11_domains_and_15_solution_packs(client):
    assert len(DATASET_CATALOG) == 100
    assert len(DOMAIN_FILTERS) == 11
    assert len(SOLUTION_PACKS) == 15

    r_stats = client.get("/api/v1/stats")
    assert r_stats.status_code == 200
    stats = r_stats.json()["data"]
    assert stats["total_datasets"] == 100
    assert stats["solution_packs"] == 15
    assert stats["connectors_supported"] == len(CONNECTOR_MAP)

    r_domains = client.get("/api/v1/domains")
    assert r_domains.status_code == 200
    domains = {d["domain"]: d["count"] for d in r_domains.json()["data"]}
    assert len(domains) == 11
    for new_domain in [
        "Cybersecurity",
        "Climate & Environment",
        "Space & Astronomy",
        "Education & Research",
        "Government & Public Data",
    ]:
        assert domains.get(new_domain, 0) >= 7


def test_phase4_connectors_normalize_parquet_safe_and_hf_sync_registry():
    # Every registered catalog connector must instantiate cleanly
    for entry in DATASET_CATALOG:
        conn = get_connector(entry["connector"], config={"dataset_slug": entry["slug"]})
        assert conn is not None, f"Missing connector {entry['connector']} for {entry['slug']}"

    # Representative normalizer smoke checks across new Phase 2 domains
    nvd = get_connector("nvd-cves")
    nvd_rows = nvd.normalize([{
        "cve": {
            "id": "CVE-2026-0001",
            "sourceIdentifier": "nvd@nist.gov",
            "vulnStatus": "Analyzed",
            "published": "2026-12-01T00:00:00Z",
            "descriptions": [{"lang": "en", "value": "Buffer overflow in parser"}],
            "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 9.8, "baseSeverity": "CRITICAL"}}]},
        }
    }])
    assert nvd_rows[0]["cve_id"] == "CVE-2026-0001" and nvd_rows[0]["base_score"] == 9.8

    exo = get_connector("nasa-exoplanets")
    exo_rows = exo.normalize([{
        "pl_name": "Kepler-186 f",
        "hostname": "Kepler-186",
        "discoverymethod": "Transit",
        "disc_year": 2014,
        "pl_orbper": 129.9,
        "pl_rade": 1.17,
        "sy_dist": 178.5,
    }])
    assert exo_rows[0]["planet_name"] == "Kepler-186 f" and exo_rows[0]["radius_earth"] == 1.17

    # Verify Hugging Face primary registry syncs all 100 entries cleanly
    mem_hf = MemoryStorageProvider("hf", configured=True)
    with patch.object(storage_mod.storage_manager, "_providers", {"hf": mem_hf}):
        res = storage_mod.storage_manager.update_registry(DATASET_CATALOG)
        assert res.get("hf") is True
        loaded = storage_mod.storage_manager.get_registry()
        assert len(loaded) == 100

        df = pd.DataFrame(exo_rows)
        up = storage_mod.storage_manager.upload_dataset(
            df, "Exoplanets", "nasa-confirmed-exoplanets", {"slug": "nasa-confirmed-exoplanets"}, version="1.0.0"
        )
        assert up["backends"]["hf"]["ok"] is True


def test_buildpilot_matches_new_domains(client):
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "u4p2@example.com", "username": "u4_p2", "password": "StrongPass!123"},
    ).json()["data"]
    hdr = {"Authorization": f"Bearer {reg['access_token']}"}

    r_sec = client.post(
        "/api/v1/buildpilot/analyze",
        json={"input": "Build a NVD CVE and EPSS cybersecurity vulnerability scanner"},
        headers=hdr,
    )
    assert r_sec.status_code == 200
    bp = r_sec.json()["data"]
    assert bp["solution_pack"] == "cybersecurity-intel-pack"
    assert bp["url_to_api_failover"]["recommended"] is False


def test_f1_standings_fallback_to_previous_season():
    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    calls = []

    def _fake_get(url, **kwargs):
        calls.append(url)
        if "/current/driverStandings.json" in url:
            return _FakeResp({"MRData": {"StandingsTable": {"season": "2027", "StandingsLists": []}}})
        if "/2026/driverStandings.json" in url:
            return _FakeResp({
                "MRData": {
                    "StandingsTable": {
                        "season": "2026",
                        "StandingsLists": [{
                            "DriverStandings": [{
                                "position": "1",
                                "points": "400",
                                "wins": "8",
                                "Driver": {"givenName": "Lando", "familyName": "Norris", "nationality": "British"},
                                "Constructors": [{"name": "McLaren"}],
                            }]
                        }],
                    }
                }
            })
        if "/current/constructorStandings.json" in url:
            return _FakeResp({"MRData": {"StandingsTable": {"season": "2027", "StandingsLists": []}}})
        if "/2026/constructorStandings.json" in url:
            return _FakeResp({
                "MRData": {
                    "StandingsTable": {
                        "season": "2026",
                        "StandingsLists": [{
                            "ConstructorStandings": [{
                                "position": "1",
                                "points": "700",
                                "wins": "14",
                                "Constructor": {"name": "McLaren", "nationality": "British"},
                            }]
                        }],
                    }
                }
            })
        raise AssertionError(f"Unexpected URL: {url}")

    drv = get_connector("f1-drivers")
    con = get_connector("f1-constructors")
    with patch.object(drv, "_get", side_effect=_fake_get), patch.object(con, "_get", side_effect=_fake_get):
        d_rows = drv.normalize(drv.validate(drv.download())[0])
        c_rows = con.normalize(con.validate(con.download())[0])

    assert len(d_rows) == 1 and d_rows[0]["driver"] == "Lando Norris"
    assert len(c_rows) == 1 and c_rows[0]["constructor"] == "McLaren"
    assert any("/2026/driverStandings.json" in u for u in calls)
    assert any("/2026/constructorStandings.json" in u for u in calls)
