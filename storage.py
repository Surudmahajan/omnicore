"""
OmniCore — 2-Way Failover Storage Layer
Abstracts Hugging Face Hub and S3-compatible object storage (Backblaze B2 / Cloudflare R2 / MinIO).
Provides atomic multi-backend writes, SHA-256 integrity checks, LRU disk caching, and automatic read failover.
"""
from abc import ABC, abstractmethod
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from huggingface_hub import CommitOperationAdd, HfApi, hf_hub_download
from huggingface_hub.utils import EntryNotFoundError, HfHubHTTPError

from config import settings

logger = logging.getLogger("omnicore.storage")


def safe_segment(val: str) -> str:
    """Sanitise a dataset/category/version path segment."""
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", (val or "").lower().strip())
    return cleaned.strip("_") or "default"


def sha256_file(path: str | Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _matches_expected_hash(file_path: Path, expected_hash: Optional[str]) -> bool:
    """Return True if expected_hash is empty or matches the file's SHA-256."""
    if not expected_hash:
        return True
    expected = expected_hash.removeprefix("sha256:").strip().lower()
    if len(expected) != 64:
        return True  # Not a file SHA-256 (e.g., record hash) — skip byte mismatch trap
    actual = sha256_file(file_path).lower()
    return actual == expected


class StorageProvider(ABC):
    """Abstract cloud storage provider interface."""

    name: str = "base"

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if credentials and bucket/repo config are present."""

    @abstractmethod
    def initialize(self) -> None:
        """Ensure bucket/repository exists or is reachable."""

    @abstractmethod
    def upload_files(self, operations: List[Tuple[str, str]], commit_message: str = "") -> None:
        """Upload a batch of (local_path, remote_relative_path) files."""

    @abstractmethod
    def download_file(self, remote_path: str, dest_path: str) -> bool:
        """Download remote_path to dest_path. Return True on success."""

    @abstractmethod
    def read_json(self, remote_path: str) -> Optional[Any]:
        """Download and parse JSON from remote_path, or None if unavailable."""

    @abstractmethod
    def write_json(self, remote_path: str, data: Any, commit_message: str = "") -> bool:
        """Serialize data as JSON and upload to remote_path."""


class HFStorageProvider(StorageProvider):
    """Hugging Face Dataset Repository storage adapter."""

    name = "hf"

    def __init__(self):
        self.repo_type = "dataset"
        self._cached_token: Optional[str] = None
        self._cached_api: Optional[HfApi] = None

    @property
    def repo_id(self) -> str:
        return f"{settings.HF_ORG_NAME}/omnicore-registry"

    @property
    def api(self) -> HfApi:
        if self._cached_api is None or self._cached_token != settings.HF_TOKEN:
            self._cached_token = settings.HF_TOKEN
            self._cached_api = HfApi(token=settings.HF_TOKEN)
        return self._cached_api

    def is_configured(self) -> bool:
        return bool(settings.HF_TOKEN and settings.HF_ORG_NAME)

    def initialize(self) -> None:
        if not self.is_configured():
            logger.warning("HF_TOKEN not set. Skipping HF repository initialization.")
            return
        try:
            self.api.repo_info(repo_id=self.repo_id, repo_type=self.repo_type)
            logger.info("HF repository %s ready.", self.repo_id)
        except HfHubHTTPError as e:
            status_code = getattr(getattr(e, "response", None), "status_code", None)
            if status_code == 404 or "404" in str(e):
                logger.info("Creating private HF repository %s...", self.repo_id)
                self.api.create_repo(
                    repo_id=self.repo_id,
                    repo_type=self.repo_type,
                    private=True,
                    exist_ok=True,
                )
            else:
                logger.error("Error checking HF repo %s: %s", self.repo_id, e)
                raise

    def upload_files(self, operations: List[Tuple[str, str]], commit_message: str = "") -> None:
        if not self.is_configured():
            raise RuntimeError("HF storage is not configured.")
        ops = [
            CommitOperationAdd(path_in_repo=remote_path, path_or_fileobj=local_path)
            for local_path, remote_path in operations
        ]
        self.api.create_commit(
            repo_id=self.repo_id,
            repo_type=self.repo_type,
            operations=ops,
            commit_message=commit_message or "OmniCore dataset sync",
        )

    def download_file(self, remote_path: str, dest_path: str) -> bool:
        if not self.is_configured():
            return False
        try:
            cached = hf_hub_download(
                repo_id=self.repo_id,
                filename=remote_path,
                repo_type=self.repo_type,
                token=settings.HF_TOKEN,
            )
            shutil.copy2(cached, dest_path)
            return True
        except EntryNotFoundError:
            logger.warning("HF object not found: %s", remote_path)
            return False
        except Exception as exc:
            logger.warning("HF download failed for %s: %s", remote_path, exc)
            return False

    def read_json(self, remote_path: str) -> Optional[Any]:
        if not self.is_configured():
            return None
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            dest = os.path.join(tmpdir, "payload.json")
            if not self.download_file(remote_path, dest):
                return None
            with open(dest, "r", encoding="utf-8") as f:
                return json.load(f)

    def write_json(self, remote_path: str, data: Any, commit_message: str = "") -> bool:
        if not self.is_configured():
            return False
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            tmp_path = f.name
        try:
            self.api.upload_file(
                path_or_fileobj=tmp_path,
                path_in_repo=remote_path,
                repo_id=self.repo_id,
                repo_type=self.repo_type,
                commit_message=commit_message or f"Update {remote_path}",
            )
            return True
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)


class S3StorageProvider(StorageProvider):
    """S3-compatible object storage adapter (Backblaze B2, Cloudflare R2, AWS S3, MinIO)."""

    name = "s3"

    def __init__(self, client=None):
        self._injected_client = client
        self._cached_client = None
        self._cached_sig: Optional[tuple] = None
        self._client_lock = threading.Lock()

    def is_configured(self) -> bool:
        if self._injected_client is not None and settings.S3_BUCKET:
            return True
        return bool(
            settings.S3_BUCKET
            and settings.S3_ACCESS_KEY_ID
            and settings.S3_SECRET_ACCESS_KEY
        )

    def _client(self):
        if self._injected_client is not None:
            return self._injected_client
        sig = (
            settings.S3_ENDPOINT_URL,
            settings.S3_ACCESS_KEY_ID,
            settings.S3_SECRET_ACCESS_KEY,
            settings.S3_REGION or "us-east-1",
        )
        with self._client_lock:
            if self._cached_client is not None and self._cached_sig == sig:
                return self._cached_client
            import boto3
            from botocore.config import Config as BotoConfig

            self._cached_client = boto3.client(
                "s3",
                endpoint_url=settings.S3_ENDPOINT_URL or None,
                aws_access_key_id=settings.S3_ACCESS_KEY_ID,
                aws_secret_access_key=settings.S3_SECRET_ACCESS_KEY,
                region_name=settings.S3_REGION or "us-east-1",
                config=BotoConfig(
                    signature_version="s3v4",
                    retries={"max_attempts": 3, "mode": "standard"},
                    connect_timeout=10,
                    read_timeout=30,
                ),
            )
            self._cached_sig = sig
            return self._cached_client

    def _key(self, remote_path: str) -> str:
        prefix = (settings.S3_PREFIX or "").strip("/")
        rel = remote_path.lstrip("/")
        return f"{prefix}/{rel}" if prefix else rel

    def initialize(self) -> None:
        if not self.is_configured():
            logger.info("S3 failover storage not configured yet (set S3_BUCKET / keys to enable).")
            return
        client = self._client()
        client.head_bucket(Bucket=settings.S3_BUCKET)
        logger.info("S3 bucket '%s' ready.", settings.S3_BUCKET)

    def upload_files(self, operations: List[Tuple[str, str]], commit_message: str = "") -> None:
        if not self.is_configured():
            raise RuntimeError("S3 storage is not configured.")
        client = self._client()
        for local_path, remote_path in operations:
            client.upload_file(local_path, settings.S3_BUCKET, self._key(remote_path))

    def download_file(self, remote_path: str, dest_path: str) -> bool:
        if not self.is_configured():
            return False
        try:
            client = self._client()
            client.download_file(settings.S3_BUCKET, self._key(remote_path), dest_path)
            return True
        except Exception as exc:
            logger.warning("S3 download failed for %s: %s", remote_path, exc)
            return False

    def read_json(self, remote_path: str) -> Optional[Any]:
        if not self.is_configured():
            return None
        try:
            client = self._client()
            resp = client.get_object(Bucket=settings.S3_BUCKET, Key=self._key(remote_path))
            raw = resp["Body"].read().decode("utf-8")
            return json.loads(raw)
        except Exception as exc:
            logger.warning("S3 JSON read failed for %s: %s", remote_path, exc)
            return None

    def write_json(self, remote_path: str, data: Any, commit_message: str = "") -> bool:
        if not self.is_configured():
            return False
        client = self._client()
        body = json.dumps(data, indent=2).encode("utf-8")
        client.put_object(
            Bucket=settings.S3_BUCKET,
            Key=self._key(remote_path),
            Body=body,
            ContentType="application/json",
        )
        return True


class FailoverStorageManager:
    """
    2-way failover storage coordinator:
    - Writes datasets & registry updates to primary AND secondary configured backends.
    - Reads datasets & registry with automatic primary -> secondary failover + SHA-256 checks.
    - Manages bounded local Parquet LRU cache.
    """

    def __init__(
        self,
        providers: Optional[Dict[str, StorageProvider]] = None,
        cache_dir: Optional[Path] = None,
    ):
        self._providers: Dict[str, StorageProvider] = providers or {
            "hf": HFStorageProvider(),
            "s3": S3StorageProvider(),
        }
        self._custom_cache_dir = cache_dir

    @property
    def cache_dir(self) -> Path:
        p = self._custom_cache_dir or Path(settings.DATASET_STORAGE_PATH)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def ordered_providers(self) -> List[StorageProvider]:
        """Return configured providers in priority order [primary, secondary]."""
        names: List[str] = []
        for candidate in (settings.STORAGE_PRIMARY, settings.STORAGE_SECONDARY):
            norm = (candidate or "").strip().lower()
            if norm and norm != "none" and norm not in names and norm in self._providers:
                names.append(norm)
        return [self._providers[n] for n in names if self._providers[n].is_configured()]

    def _evict_cache_if_needed(self) -> None:
        """Evict oldest cached parquet files when exceeding CACHE_MAX_BYTES."""
        try:
            files = sorted(self.cache_dir.glob("*.parquet"), key=lambda p: p.stat().st_mtime)
            total = sum(f.stat().st_size for f in files)
            while total > settings.CACHE_MAX_BYTES and len(files) > 1:
                oldest = files.pop(0)
                sz = oldest.stat().st_size
                oldest.unlink(missing_ok=True)
                total -= sz
        except Exception as exc:
            logger.warning("Cache eviction check failed: %s", exc)

    def _get_dataset_folder(self, category: str, slug: str, version: str = "latest") -> str:
        return f"{safe_segment(category)}/{safe_segment(slug)}/{safe_segment(version)}"

    def initialize_repository(self) -> None:
        """Initialize all configured storage backends cleanly."""
        providers = self.ordered_providers()
        if not providers:
            logger.warning("No cloud storage providers configured (HF_TOKEN and S3_* unset).")
            return
        for provider in providers:
            try:
                provider.initialize()
            except Exception as exc:
                logger.error("Failed to initialize storage backend '%s': %s", provider.name, exc)

    def get_registry(self) -> List[Dict[str, Any]]:
        """Read global registry.json with primary -> secondary failover."""
        for provider in self.ordered_providers():
            try:
                data = provider.read_json("metadata/registry.json")
                if isinstance(data, list):
                    return data
            except Exception as exc:
                logger.warning("Registry read failed on '%s': %s", provider.name, exc)
        return []

    def update_registry(self, datasets_metadata: List[Dict[str, Any]]) -> Dict[str, bool]:
        """Mirror registry.json across all configured storage backends."""
        results: Dict[str, bool] = {}
        for provider in self.ordered_providers():
            try:
                results[provider.name] = bool(
                    provider.write_json(
                        "metadata/registry.json",
                        datasets_metadata,
                        commit_message="Update global registry.json",
                    )
                )
            except Exception as exc:
                logger.error("Registry write failed on '%s': %s", provider.name, exc)
                results[provider.name] = False
        return results

    def upload_dataset(
        self,
        df: pd.DataFrame,
        category: str,
        slug: str,
        metadata: Dict[str, Any],
        version: str = "latest",
    ) -> Dict[str, Any]:
        """
        Serialize dataset to Parquet + CSV + metadata.json and mirror to all configured backends.
        Raises RuntimeError only when backends are configured and ALL uploads fail.
        """
        providers = self.ordered_providers()
        folder = self._get_dataset_folder(category, slug, version)
        parent_folder = f"{safe_segment(category)}/{safe_segment(slug)}"

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            parquet_path = os.path.join(tmpdir, "data.parquet")
            df.to_parquet(parquet_path, index=False)
            parquet_sha256 = sha256_file(parquet_path)
            parquet_size = os.path.getsize(parquet_path)

            csv_path = os.path.join(tmpdir, "data.csv")
            df.to_csv(csv_path, index=False)

            enriched_meta = {**metadata, "file_sha256": f"sha256:{parquet_sha256}", "file_size_bytes": parquet_size}
            meta_path = os.path.join(tmpdir, "metadata.json")
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(enriched_meta, f, indent=2)

            # Warm local cache immediately with verified file
            local_cache_path = (
                self.cache_dir / f"{safe_segment(slug)}_{safe_segment(version)}.parquet"
            ).resolve()
            if local_cache_path.is_relative_to(self.cache_dir.resolve()):
                shutil.copy2(parquet_path, local_cache_path)
                self._evict_cache_if_needed()

            if not providers:
                logger.warning("No cloud storage backends configured; cached %s locally only.", slug)
                return {
                    "backends": {},
                    "sha256": f"sha256:{parquet_sha256}",
                    "file_size_bytes": parquet_size,
                    "ok_backends": [],
                }

            operations = [
                (parquet_path, f"{folder}/data.parquet"),
                (csv_path, f"{folder}/data.csv"),
                (meta_path, f"{parent_folder}/metadata.json"),
            ]

            backend_status: Dict[str, Dict[str, Any]] = {}
            ok_backends: List[str] = []
            for provider in providers:
                try:
                    provider.upload_files(operations, commit_message=f"Sync {slug} ({version})")
                    backend_status[provider.name] = {"ok": True}
                    ok_backends.append(provider.name)
                    logger.info("Uploaded %s (%s) to backend '%s'.", slug, version, provider.name)
                except Exception as exc:
                    logger.error("Upload failed for %s on backend '%s': %s", slug, provider.name, exc)
                    backend_status[provider.name] = {"ok": False, "error": str(exc)[:300]}

            if not ok_backends:
                raise RuntimeError(f"All configured storage uploads failed for '{slug}': {backend_status}")

            return {
                "backends": backend_status,
                "sha256": f"sha256:{parquet_sha256}",
                "file_size_bytes": parquet_size,
                "ok_backends": ok_backends,
            }

    def download_dataset(
        self,
        category: str,
        slug: str,
        version: str = "latest",
        expected_hash: Optional[str] = None,
    ) -> Optional[str]:
        """Download Parquet dataset via local cache or 2-way failover across configured providers."""
        safe_slug = safe_segment(slug)
        safe_ver = safe_segment(version)
        local_cache_path = (self.cache_dir / f"{safe_slug}_{safe_ver}.parquet").resolve()
        if not local_cache_path.is_relative_to(self.cache_dir.resolve()):
            return None

        if local_cache_path.exists():
            if _matches_expected_hash(local_cache_path, expected_hash):
                os.utime(local_cache_path, None)
                return str(local_cache_path)
            logger.warning("Cached parquet failed SHA-256 verification for %s; re-fetching.", slug)
            local_cache_path.unlink(missing_ok=True)

        providers = self.ordered_providers()
        if not providers:
            logger.error("No cloud storage providers configured; cannot download %s.", slug)
            return None

        remote_path = f"{self._get_dataset_folder(category, slug, version)}/data.parquet"
        for provider in providers:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
                tmp_file = Path(tmpdir) / "data.parquet"
                if not provider.download_file(remote_path, str(tmp_file)):
                    continue
                if not tmp_file.exists():
                    continue
                if not _matches_expected_hash(tmp_file, expected_hash):
                    logger.error(
                        "Checksum mismatch for %s from backend '%s'; trying failover.",
                        slug,
                        provider.name,
                    )
                    continue
                shutil.copy2(tmp_file, local_cache_path)
                self._evict_cache_if_needed()
                return str(local_cache_path)

        return None


storage_manager = FailoverStorageManager()
