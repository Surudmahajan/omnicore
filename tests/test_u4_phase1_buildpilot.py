import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from ai_router import ai_router
from database import Base, db_session, engine
from main import app
from rate_limit import limiter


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


def _register(client, email="u4@example.com", username="u4_tester"):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "username": username, "password": "StrongPass!123"},
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_buildpilot_matched_query_no_failover(client):
    reg = _register(client)
    hdr = {"Authorization": f"Bearer {reg['access_token']}"}

    r = client.post(
        "/api/v1/buildpilot/analyze",
        json={"input": "I want to build a Hospital Finder app with world countries"},
        headers=hdr,
    )
    assert r.status_code == 200
    bp = r.json()["data"]
    assert bp["blueprint_version"] == "1.0"
    assert bp["coverage_status"] in ("matched", "partial")
    assert bp["url_to_api_failover"]["recommended"] is False
    assert len(bp["recommended_datasets"]) >= 1
    assert bp["solution_pack"] == "hospital-finder-pack"


def test_buildpilot_unmatched_query_triggers_url_to_api_failover(client):
    reg = _register(client, "u4b@example.com", "u4_failover")
    hdr = {"Authorization": f"Bearer {reg['access_token']}"}

    r = client.post(
        "/api/v1/buildpilot/analyze",
        json={"input": "Build a medieval samurai armor blacksmith auction tracker"},
        headers=hdr,
    )
    assert r.status_code == 200
    bp = r.json()["data"]
    assert bp["coverage_status"] == "fallback_url_to_api"
    assert bp["recommended_datasets"] == []
    assert bp["solution_pack"] is None
    assert bp["url_to_api_failover"]["recommended"] is True
    assert bp["url_to_api_failover"]["target_route"] == "/extractor"
    assert "samurai" in bp["url_to_api_failover"]["suggested_hint"].lower()
    assert len(bp["url_to_api_failover"]["example_sources"]) >= 1
    assert "python" in bp["code_examples"]


def test_buildpilot_ai_failover_response_preserves_contract(client):
    reg = _register(client, "u4c@example.com", "u4_ai_failover")
    hdr = {"Authorization": f"Bearer {reg['access_token']}"}

    ai_payload = {
        "project_type": "Beekeeping Hive Telemetry",
        "detected_domain": "Custom Web Extraction",
        "secondary_domains": [],
        "summary": "No curated apiculture dataset matches directly; use URL-to-API.",
        "solution_pack": None,
        "recommended_datasets": [],
        "suggested_filters": ["page", "page_size"],
        "estimated_integration_time": "20 minutes",
        "difficulty": "Beginner",
        "coverage_status": "fallback_url_to_api",
        "url_to_api_failover": {
            "recommended": True,
            "reason": "Curated catalog lacks beekeeping hive logs.",
            "suggested_hint": "beekeeping hive inspection logs",
            "example_sources": ["Public agricultural extension tables"],
        },
        "quick_start": ["Open URL-to-API"],
        "code_examples": {"python": "print('ok')"},
    }

    async def fake_meta(*args, **kwargs):
        return {
            "content": json.dumps(ai_payload),
            "provider": "openrouter",
            "model": "mock-model",
        }

    with patch.object(ai_router, "is_configured", return_value=True), \
         patch.object(ai_router, "achat_with_meta", side_effect=fake_meta):
        r = client.post(
            "/api/v1/buildpilot/analyze",
            json={"input": "Build a beekeeping hive humidity tracker"},
            headers=hdr,
        )
    assert r.status_code == 200
    bp = r.json()["data"]
    assert bp["_source"] == "ai"
    assert bp["coverage_status"] == "fallback_url_to_api"
    assert bp["url_to_api_failover"]["recommended"] is True
    assert bp["url_to_api_failover"]["suggested_hint"] == "beekeeping hive inspection logs"
