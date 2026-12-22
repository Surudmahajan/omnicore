"""
OmniCore — HuggingFace Storage Adapter
Handles pushing/pulling datasets, metadata, and the global registry.json to the central omnicore-registry repository.
"""
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from huggingface_hub import CommitOperationAdd, HfApi, hf_hub_download
from huggingface_hub.utils import EntryNotFoundError, HfHubHTTPError

from config import settings

logger = logging.getLogger("omnicore.hf_storage")


def _safe_segment(val: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", val.lower().strip())
    return cleaned.strip("_") or "default"


class HFStorage:
    def __init__(self):
        self.api = HfApi(token=settings.HF_TOKEN)
        self.repo_id = f"{settings.HF_ORG_NAME}/omnicore-registry"
        self.repo_type = "dataset"

        self.cache_dir = Path(settings.DATASET_STORAGE_PATH)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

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

    def initialize_repository(self):
        """Ensure the omnicore-registry repository exists on HF."""
        if not settings.HF_TOKEN:
            logger.warning("HF_TOKEN not set. Skipping repository initialization.")
            return

        try:
            self.api.repo_info(repo_id=self.repo_id, repo_type=self.repo_type)
            logger.info("Repository %s already exists.", self.repo_id)
        except HfHubHTTPError as e:
            status_code = getattr(getattr(e, "response", None), "status_code", None)
            if status_code == 404 or "404" in str(e):
                logger.info("Repository %s not found. Creating private repo...", self.repo_id)
                self.api.create_repo(
                    repo_id=self.repo_id,
                    repo_type=self.repo_type,
                    private=True,
                    exist_ok=True,
                )
                self.update_registry([])
            else:
                logger.error("Error checking repo %s: %s", self.repo_id, e)

    def _get_dataset_folder(self, category: str, slug: str, version: str = "latest") -> str:
        """Get sanitised folder path in the HF repo."""
        return f"{_safe_segment(category)}/{_safe_segment(slug)}/{_safe_segment(version)}"

    def get_registry(self) -> List[Dict[str, Any]]:
        """Download and parse the global registry.json from HF."""
        if not settings.HF_TOKEN:
            return []

        try:
            path = hf_hub_download(
                repo_id=self.repo_id,
                filename="metadata/registry.json",
                repo_type=self.repo_type,
                token=settings.HF_TOKEN,
            )
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except EntryNotFoundError:
            return []
        except Exception as e:
            logger.error("Failed to fetch registry.json: %s", e)
            return []

    def update_registry(self, datasets_metadata: List[Dict[str, Any]]):
        """Upload the updated registry.json to HF safely cleaning temp files."""
        if not settings.HF_TOKEN:
            return

        temp_path = None
        try:
            with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json", encoding="utf-8") as f:
                json.dump(datasets_metadata, f, indent=2)
                temp_path = f.name

            self.api.upload_file(
                path_or_fileobj=temp_path,
                path_in_repo="metadata/registry.json",
                repo_id=self.repo_id,
                repo_type=self.repo_type,
                commit_message="Update global registry.json",
            )
            logger.info("Successfully updated metadata/registry.json")
        except Exception as e:
            logger.error("Failed to update registry.json: %s", e)
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)

    def upload_dataset(self, df: pd.DataFrame, category: str, slug: str, metadata: Dict[str, Any], version: str = "latest"):
        """Convert DataFrame to Parquet and CSV, then upload atomically via create_commit."""
        if not settings.HF_TOKEN:
            logger.warning("No HF_TOKEN. Skipping upload.")
            return

        folder = self._get_dataset_folder(category, slug, version)
        parent_folder = f"{_safe_segment(category)}/{_safe_segment(slug)}"

        with tempfile.TemporaryDirectory() as tmpdir:
            parquet_path = os.path.join(tmpdir, "data.parquet")
            df.to_parquet(parquet_path, index=False)

            csv_path = os.path.join(tmpdir, "data.csv")
            df.to_csv(csv_path, index=False)

            meta_path = os.path.join(tmpdir, "metadata.json")
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(metadata, f, indent=2)

            operations = [
                CommitOperationAdd(path_in_repo=f"{folder}/data.parquet", path_or_fileobj=parquet_path),
                CommitOperationAdd(path_in_repo=f"{folder}/data.csv", path_or_fileobj=csv_path),
                CommitOperationAdd(path_in_repo=f"{parent_folder}/metadata.json", path_or_fileobj=meta_path),
            ]
            self.api.create_commit(
                repo_id=self.repo_id,
                repo_type=self.repo_type,
                operations=operations,
                commit_message=f"Sync {slug} ({version})",
            )
            logger.info("Uploaded %s (%s) to %s/%s", slug, version, self.repo_id, folder)

    def download_dataset(self, category: str, slug: str, version: str = "latest") -> Optional[str]:
        """Download Parquet file to bounded local cache and return its path."""
        safe_slug = _safe_segment(slug)
        safe_ver = _safe_segment(version)
        local_cache_path = (self.cache_dir / f"{safe_slug}_{safe_ver}.parquet").resolve()
        if not local_cache_path.is_relative_to(self.cache_dir.resolve()):
            return None

        if local_cache_path.exists():
            os.utime(local_cache_path, None)
            return str(local_cache_path)

        if not settings.HF_TOKEN:
            logger.error("No HF_TOKEN. Cannot download dataset.")
            return None

        folder = self._get_dataset_folder(category, slug, version)
        try:
            path = hf_hub_download(
                repo_id=self.repo_id,
                filename=f"{folder}/data.parquet",
                repo_type=self.repo_type,
                token=settings.HF_TOKEN,
            )
            import shutil
            shutil.copy2(path, local_cache_path)
            self._evict_cache_if_needed()
            return str(local_cache_path)
        except EntryNotFoundError:
            logger.error("Dataset %s version %s not found in HF.", slug, version)
            return None
        except Exception as e:
            logger.error("Failed to download dataset %s: %s", slug, e)
            return None


hf_storage = HFStorage()
