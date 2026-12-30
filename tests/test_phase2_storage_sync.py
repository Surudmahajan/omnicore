import json
from pathlib import Path
import sqlite3
from unittest.mock import MagicMock, patch

from alembic import command
from alembic.config import Config
import pandas as pd
import pytest

from acquisition import AcquisitionPipeline
from connectors import CONNECTOR_MAP, get_connector
from config import settings
from database import Base, db_session, engine
from datasets import DATASET_CATALOG, DOMAIN_FILTERS, SOLUTION_PACKS, seed_datasets
from models import Dataset
from storage import FailoverStorageManager, S3StorageProvider, StorageProvider, sha256_file

BACKEND_DIR = Path(__file__).resolve().parent.parent


# ── Helpers ───────────────────────────────────────────────────────────────────

class MemoryStorageProvider(StorageProvider):
    """In-memory mock StorageProvider for deterministic failover testing."""

    def __init__(self, name: str, configured: bool = True, fail_upload: bool = False, fail_download: bool = False, corrupt_download: bool = False):
        self.name = name
        self._configured = configured
        self.fail_upload = fail_upload
        self.fail_download = fail_download
        self.corrupt_download = corrupt_download
        self.files: dict[str, bytes] = {}
        self.json_store: dict[str, object] = {}

    def is_configured(self) -> bool:
        return self._configured

    def initialize(self) -> None:
        pass

    def upload_files(self, operations, commit_message: str = "") -> None:
        if self.fail_upload:
            raise RuntimeError(f"{self.name} upload outage")
        for local_path, remote_path in operations:
            self.files[remote_path] = Path(local_path).read_bytes()

    def download_file(self, remote_path: str, dest_path: str) -> bool:
        if self.fail_download or remote_path not in self.files:
            return False
        data = b"CORRUPTED_BYTES" if self.corrupt_download else self.files[remote_path]
        Path(dest_path).write_bytes(data)
        return True

    def read_json(self, remote_path: str):
        if self.fail_download:
            return None
        return self.json_store.get(remote_path)

    def write_json(self, remote_path: str, data, commit_message: str = "") -> bool:
        if self.fail_upload:
            return False
        self.json_store[remote_path] = data
        return True


# ── 1. Catalog & Anti-Mock Verification ───────────────────────────────────────

def test_catalog_has_100_verified_datasets_and_valid_connectors():
    assert len(DATASET_CATALOG) == 100
    slugs = [d["slug"] for d in DATASET_CATALOG]
    assert len(set(slugs)) == len(slugs), "Duplicate dataset slugs detected"

    domains = {d["domain"] for d in DATASET_CATALOG}
    assert set(DOMAIN_FILTERS) == domains

    for d in DATASET_CATALOG:
        assert d["connector"] in CONNECTOR_MAP, f"Missing connector in CONNECTOR_MAP for {d['slug']}: {d['connector']}"
        assert d["endpoint"] == f"/api/v1/datasets/{d['slug']}/data"

    # All solution pack slugs must resolve to active catalog entries
    slug_set = set(slugs)
    for pack in SOLUTION_PACKS:
        for ds_slug in pack["datasets"]:
            assert ds_slug in slug_set, f"Pack {pack['id']} references missing dataset {ds_slug}"


def test_no_jsonplaceholder_or_mock_urls_in_backend_sources():
    source_files = [
        "connectors.py",
        "healthcare_connectors.py",
        "electronics_connectors.py",
        "economics_connectors.py",
        "sports_connectors.py",
        "phase3_connectors.py",
        "phase4_connectors.py",
        "phase4_catalog.py",
        "datasets.py",
    ]
    for fname in source_files:
        text = (BACKEND_DIR / fname).read_text(encoding="utf-8")
        assert "jsonplaceholder.typicode.com" not in text, f"Forbidden mock URL found in {fname}"
        assert "paperswithcode.com/api/v1" not in text, f"Dead PWC URL found in {fname}"


def test_seeded_catalog_updates_remediated_metadata(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    iso_db = tmp_path / "seed_test.db"
    eng = create_engine(f"sqlite:///{iso_db.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    LocalSession = sessionmaker(bind=eng)
    with LocalSession() as db:
        seed_datasets(db)
        total = db.query(Dataset).filter_by(is_active=True).count()
        assert total == 100

        # Simulate stale legacy metadata before Phase 2 upgrade, then re-seed
        so = db.query(Dataset).filter_by(slug="stackoverflow-survey").first()
        so.category = "Healthcare"
        db.commit()

        seed_datasets(db)
        db.refresh(so)
        assert so.category == "Software Engineering"
        gdp = db.query(Dataset).filter_by(slug="global-gdp-indicators").first()
        assert gdp is not None
        assert gdp.domain == "Economics & Finance"
    eng.dispose()


# ── 2. Alembic Migration Verification ─────────────────────────────────────────

def test_alembic_upgrades_legacy_main_schema_preserving_users(tmp_path, monkeypatch):
    legacy_db = tmp_path / "legacy_main.db"
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL
        );
        INSERT INTO users (id, email, username, password_hash, is_active, created_at)
        VALUES ('u-1', 'keep@omnicore.dev', 'keepuser', 'hashval', 1, '2026-07-01T00:00:00Z');
        CREATE TABLE datasets (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            domain TEXT NOT NULL,
            category TEXT NOT NULL,
            tags TEXT NOT NULL,
            solution_packs TEXT NOT NULL,
            source TEXT NOT NULL,
            source_url TEXT NOT NULL,
            connector TEXT NOT NULL,
            license TEXT NOT NULL,
            version TEXT NOT NULL,
            sync_frequency TEXT NOT NULL,
            quality_score REAL NOT NULL,
            processing_status TEXT NOT NULL,
            popularity INTEGER NOT NULL,
            endpoint TEXT NOT NULL,
            is_active BOOLEAN NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{legacy_db.as_posix()}")
    monkeypatch.setattr(settings, "DATABASE_PATH", legacy_db.as_posix())

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "head")

    conn = sqlite3.connect(legacy_db)
    user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    ds_cols = {row[1] for row in conn.execute("PRAGMA table_info(datasets)")}
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    preserved = conn.execute("SELECT id, email, role FROM users WHERE id='u-1'").fetchone()
    conn.close()

    assert {"role", "token_version", "failed_login_count", "locked_until"}.issubset(user_cols)
    assert {"mirror_backends", "mirror_synced_at"}.issubset(ds_cols)
    assert "audit_events" in tables
    assert preserved == ("u-1", "keep@omnicore.dev", "user")


# ── 3. 2-Way Failover Storage Verification ────────────────────────────────────

def test_two_way_storage_mirror_and_read_failover(tmp_path):
    primary = MemoryStorageProvider("hf", configured=True)
    secondary = MemoryStorageProvider("s3", configured=True)
    mgr = FailoverStorageManager(providers={"hf": primary, "s3": secondary}, cache_dir=tmp_path / "cache")

    df = pd.DataFrame([{"id": 1, "name": "alpha"}, {"id": 2, "name": "beta"}])
    report = mgr.upload_dataset(df, "Software Engineering", "demo-ds", {"slug": "demo-ds"}, version="1.0.1")

    assert set(report["ok_backends"]) == {"hf", "s3"}
    assert "software_engineering/demo-ds/1_0_1/data.parquet" in primary.files
    assert "software_engineering/demo-ds/1_0_1/data.parquet" in secondary.files

    # Remove local cache & simulate HF outage + verify automatic failover to S3
    for p in (tmp_path / "cache").glob("*.parquet"):
        p.unlink()
    primary.fail_download = True

    recovered_path = mgr.download_dataset(
        "Software Engineering",
        "demo-ds",
        version="1.0.1",
        expected_hash=report["sha256"],
    )
    assert recovered_path is not None
    assert sha256_file(recovered_path) == report["sha256"].removeprefix("sha256:")


def test_storage_sha256_failover_rejects_corrupt_primary(tmp_path):
    primary = MemoryStorageProvider("hf", configured=True)
    secondary = MemoryStorageProvider("s3", configured=True)
    mgr = FailoverStorageManager(providers={"hf": primary, "s3": secondary}, cache_dir=tmp_path / "cache")

    df = pd.DataFrame([{"k": "v"}])
    report = mgr.upload_dataset(df, "Security", "sec-ds", {"slug": "sec-ds"}, version="1.0.0")

    for p in (tmp_path / "cache").glob("*.parquet"):
        p.unlink()
    primary.corrupt_download = True  # Primary returns corrupt bytes

    recovered = mgr.download_dataset("Security", "sec-ds", "1.0.0", expected_hash=report["sha256"])
    assert recovered is not None
    assert sha256_file(recovered) == report["sha256"].removeprefix("sha256:")


def test_storage_tolerates_secondary_upload_error_but_raises_if_all_fail(tmp_path):
    primary = MemoryStorageProvider("hf", configured=True)
    secondary = MemoryStorageProvider("s3", configured=True, fail_upload=True)
    mgr = FailoverStorageManager(providers={"hf": primary, "s3": secondary}, cache_dir=tmp_path / "cache")

    df = pd.DataFrame([{"x": 1}])
    report = mgr.upload_dataset(df, "Security", "partial-ds", {"slug": "partial-ds"}, version="1.0.0")
    assert report["ok_backends"] == ["hf"]
    assert report["backends"]["s3"]["ok"] is False

    primary.fail_upload = True
    with pytest.raises(RuntimeError):
        mgr.upload_dataset(df, "Security", "total-fail", {"slug": "total-fail"}, version="1.0.0")


def test_s3_provider_uses_endpoint_and_prefix(monkeypatch):
    monkeypatch.setattr(settings, "S3_BUCKET", "omnicore-backup")
    monkeypatch.setattr(settings, "S3_PREFIX", "omnicore-registry")
    mock_client = MagicMock()
    s3 = S3StorageProvider(client=mock_client)
    assert s3.is_configured() is True
    assert s3.write_json("metadata/registry.json", [{"slug": "a"}]) is True
    mock_client.put_object.assert_called_once()
    assert mock_client.put_object.call_args.kwargs["Key"] == "omnicore-registry/metadata/registry.json"


# ── 4. Remediated & New Connector Normalization Tests ─────────────────────────

def test_connector_normalizers_handle_real_shapes():
    # WorldBank indicator selection by slug
    wb_gdp = get_connector("worldbank", {"dataset_slug": "global-gdp-indicators"})
    assert wb_gdp.indicator == "NY.GDP.MKTP.CD"
    wb_inf = get_connector("worldbank", {"dataset_slug": "global-inflation-rates"})
    assert wb_inf.indicator == "FP.CPI.TOTL.ZG"

    # BaseConnector rejects 0-record sync results
    pypi = get_connector("pypi")
    with patch.object(pypi, "download", return_value=[]):
        res = pypi.sync()
    assert res.success is False
    assert "0 valid records" in (res.error or "")

    # PyPI normalize
    norm_pypi = pypi.normalize([{"project": "fastapi", "download_count": 123456}])
    assert norm_pypi[0]["package"] == "fastapi"
    assert norm_pypi[0]["downloads_30d"] == 123456

    # OSV normalize
    osv = get_connector("osv")
    norm_osv = osv.normalize([{"id": "GHSA-1", "_ecosystem": "PyPI", "_package": "requests", "summary": "bug", "database_specific": {"severity": "HIGH"}}])
    assert norm_osv[0]["advisory_id"] == "GHSA-1"
    assert norm_osv[0]["severity"] == "HIGH"

    # CMS Hospitals normalize
    hosp = get_connector("hospitals")
    valid_h, _ = hosp.validate([{"facility_id": "010001", "facility_name": "GENERAL HOSPITAL", "citytown": "DOTHAN", "state": "AL"}])
    norm_h = hosp.normalize(valid_h)
    assert norm_h[0]["name"] == "GENERAL HOSPITAL"
    assert norm_h[0]["city"] == "DOTHAN"

    # USGS Earthquakes normalize
    quakes = get_connector("usgs-earthquakes")
    norm_q = quakes.normalize([{"id": "us1", "properties": {"mag": 5.1, "place": "Pacific", "time": 1700000000000, "tsunami": 0}, "geometry": {"coordinates": [10.0, 20.0, 15.0]}}])
    assert norm_q[0]["event_id"] == "us1"
    assert norm_q[0]["magnitude"] == 5.1
    assert norm_q[0]["depth_km"] == 15.0

    # Countries ISO normalize
    countries = get_connector("restcountries", {"dataset_slug": "world-countries"})
    norm_c = countries.normalize([{"cca2": "IN", "cca3": "IND", "name": {"common": "India"}, "capital": ["New Delhi"], "region": "Asia", "subregion": "Southern Asia", "_population": 1400000000, "latlng": [20.0, 77.0]}])
    assert norm_c[0]["iso2"] == "IN"
    assert norm_c[0]["population"] == 1400000000


def test_integrity_hash_columns_fit_prefixed_sha256():
    from models import CustomDataset, Dataset, DatasetVersion

    sample = "sha256:" + ("a" * 64)
    assert len(sample) == 71
    for model in (Dataset, DatasetVersion, CustomDataset):
        length = getattr(model.__table__.c.integrity_hash.type, "length", None)
        assert length is not None and length >= len(sample)


# ── 5. OOM & Memory-Leak Safeguards ──────────────────────────────────────────

def test_arduino_connector_streams_json_without_full_doc_load():
    from electronics_connectors import ArduinoLibrariesConnector

    payload = json.dumps({
        "libraries": [
            {
                "name": "ArduinoJson",
                "version": "6.21.0",
                "author": "Benoit",
                "sentence": "Old",
                "paragraph": "X" * 600,
                "architectures": ["*"],
                "types": ["Contributed"],
                "extra_unused_blob": "Z" * 1000,
            },
            {
                "name": "ArduinoJson",
                "version": "7.2.1",
                "author": "Benoit",
                "sentence": "Efficient JSON library",
                "paragraph": "Y" * 500,
                "architectures": ["avr", "esp32"],
                "types": ["Contributed"],
            },
            {
                "name": "FastLED",
                "version": "3.7.0",
                "author": "Daniel",
                "sentence": "LED control",
                "architectures": ["*"],
                "types": ["Contributed"],
            },
        ]
    }).encode("utf-8")

    class FakeStreamResponse:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def raise_for_status(self):
            return None
        def iter_bytes(self, chunk_size=131072):
            for i in range(0, len(payload), 47):
                yield payload[i : i + 47]

    conn = ArduinoLibrariesConnector()
    conn._client.stream = lambda method, url: FakeStreamResponse()
    res = conn.sync()
    assert res.success is True
    assert res.record_count == 2
    assert conn._client is None  # closed cleanly after sync
    by_name = {r["library_name"]: r for r in res.records}
    assert by_name["ArduinoJson"]["version"] == "7.2.1"
    assert len(by_name["ArduinoJson"]["paragraph"]) <= 300
    assert by_name["FastLED"]["architectures"] == "*"


def test_sync_scheduler_bounds_concurrency_and_caps_cycle(monkeypatch):
    import sync as sync_mod

    assert sync_mod._SYNC_SEMAPHORE._initial_value == 1
    assert settings.SYNC_STARTUP_DELAY_SECONDS >= 30

    called: list[str] = []
    monkeypatch.setattr(sync_mod, "_sync_worker", lambda slug: called.append(slug))
    monkeypatch.setattr(settings, "SYNC_MAX_PER_CYCLE", 2)
    monkeypatch.setattr(sync_mod.time, "sleep", lambda _: None)

    sched = sync_mod.SyncScheduler(check_interval_seconds=3600, startup_delay_seconds=0)
    with patch.object(sync_mod, "db_session") as mock_db_ctx:
        mock_db = MagicMock()
        mock_ds = []
        for s in ("ds-1", "ds-2", "ds-3", "ds-4"):
            d = MagicMock()
            d.slug = s
            d.sync_frequency = "daily"
            d.next_sync = None
            mock_ds.append(d)
        mock_db.query.return_value.filter_by.return_value.filter.return_value.all.return_value = mock_ds
        mock_db_ctx.return_value.__enter__.return_value = mock_db
        sched._check_and_sync()

    assert called == ["ds-1", "ds-2"]


def test_s3_storage_provider_reuses_cached_client(monkeypatch):
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://s3.example.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "ak")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setattr(settings, "S3_REGION", "us-east-1")

    created = []
    with patch("boto3.client", side_effect=lambda *a, **kw: created.append(object()) or created[-1]):
        p = S3StorageProvider()
        c1 = p._client()
        c2 = p._client()
        assert c1 is c2
        assert len(created) == 1
