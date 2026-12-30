"""
OmniCore — Connector Engine
All data source connectors implementing a common BaseConnector interface.
Every connector pulls real, live public data — zero mocks or synthetic placeholders.

Each connector implements:
    download()         -> raw data retrieval
    validate()         -> structural validation
    normalize()        -> schema normalisation
    extract_metadata() -> schema and field definitions
    calculate_quality()-> quality scoring and statistics
    publish()          -> (optional) custom publish steps
    sync()             -> full synchronisation cycle
"""
import csv
import hashlib
import io
import json
import logging
import os
import time
import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx

logger = logging.getLogger("omnicore.connectors")

DEFAULT_USER_AGENT = "OmniCore/2.0 (https://github.com/Surudmahajan/omnicore)"


# ── Connector Result ──────────────────────────────────────────────────────────

@dataclass
class ConnectorResult:
    success: bool
    records: list[dict] = field(default_factory=list)
    record_count: int = 0
    file_size_bytes: int = 0
    schema_info: dict = field(default_factory=dict)
    statistics: dict = field(default_factory=dict)
    quality_score: float = 0.0
    integrity_hash: str = ""
    error: Optional[str] = None
    metadata: dict = field(default_factory=dict)
    downloaded_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )


# ── Base Connector ────────────────────────────────────────────────────────────

class BaseConnector(ABC):
    """Abstract base class for all OmniCore data connectors."""

    name: str = "base"
    timeout: int = 60

    def __init__(self, config: Optional[dict] = None):
        self.config = config or {}
        self._client = httpx.Client(
            timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": DEFAULT_USER_AGENT},
        )

    def _request(
        self,
        method: str,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
        json_body: Optional[Any] = None,
        max_retries: int = 4,
    ) -> httpx.Response:
        """Perform an HTTP request with exponential backoff on 429 or 5xx."""
        for attempt in range(max_retries):
            try:
                response = self._client.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    json=json_body,
                )
                if response.status_code == 429:
                    raw_ra = response.headers.get("Retry-After")
                    retry_after = 2 ** attempt
                    if raw_ra:
                        try:
                            retry_after = int(raw_ra)
                        except ValueError:
                            try:
                                dt = parsedate_to_datetime(raw_ra)
                                retry_after = max(1, int((dt - datetime.now(timezone.utc)).total_seconds()))
                            except Exception:
                                retry_after = 2 ** attempt
                    retry_after = min(max(1, retry_after), 30)
                    logger.warning("Rate limited by %s. Waiting %ds.", url, retry_after)
                    time.sleep(retry_after)
                    continue
                if response.status_code >= 500:
                    logger.warning("Server error %d from %s. Retrying.", response.status_code, url)
                    time.sleep(2 ** attempt)
                    continue
                return response
            except httpx.TimeoutException:
                if attempt == max_retries - 1:
                    raise
                time.sleep(2 ** attempt)
        raise RuntimeError(f"Failed to {method} {url} after {max_retries} attempts.")

    def _get(
        self,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
        max_retries: int = 4,
    ) -> httpx.Response:
        return self._request("GET", url, params=params, headers=headers, max_retries=max_retries)

    def _post(
        self,
        url: str,
        json_body: Optional[Any] = None,
        headers: Optional[dict] = None,
        max_retries: int = 4,
    ) -> httpx.Response:
        return self._request("POST", url, headers=headers, json_body=json_body, max_retries=max_retries)

    @abstractmethod
    def download(self) -> list[dict]:
        """Download raw records from the source."""

    @abstractmethod
    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        """Validate records. Returns (valid_records, warnings)."""

    @abstractmethod
    def normalize(self, records: list[dict]) -> list[dict]:
        """Normalise records to a consistent schema."""

    def extract_metadata(self, records: list[dict]) -> dict:
        if not records:
            return {"fields": []}
        sample = records[0]
        return {
            "fields": [
                {
                    "name": key,
                    "type": _infer_type(value),
                    "description": key.replace("_", " ").title(),
                }
                for key, value in sample.items()
            ]
        }

    def calculate_quality(self, records: list[dict]) -> tuple[float, dict]:
        if not records:
            return 0.0, {}

        total_fields = 0
        null_fields = 0
        for rec in records:
            for v in rec.values():
                total_fields += 1
                if v is None or v == "" or v == []:
                    null_fields += 1

        completeness = (1 - null_fields / max(total_fields, 1)) * 10.0
        volume_score = min(len(records) / 1000, 1.0) * 10.0
        score = round((completeness * 0.7 + volume_score * 0.3), 2)

        stats = {
            "total_records": len(records),
            "total_fields": total_fields,
            "null_fields": null_fields,
            "completeness_pct": round((1 - null_fields / max(total_fields, 1)) * 100, 2),
        }
        return score, stats

    def _compute_hash(self, records: list[dict]) -> str:
        """Stream SHA-256 across rows without materialising a full duplicate JSON buffer in RAM."""
        h = hashlib.sha256()
        h.update(b"[")
        for idx, rec in enumerate(records):
            if idx:
                h.update(b",")
            h.update(json.dumps(rec, sort_keys=True, default=str).encode("utf-8"))
        h.update(b"]")
        return h.hexdigest()

    def close(self) -> None:
        """Explicitly release HTTP connection pools rather than waiting for __del__."""
        client = getattr(self, "_client", None)
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
            self._client = None

    def publish(self, result: ConnectorResult) -> None:
        pass

    def sync(self) -> ConnectorResult:
        """
        Full synchronisation cycle:
        download -> validate -> normalize -> non-empty check -> metadata -> quality -> hash
        """
        try:
            logger.info("[%s] Starting sync.", self.name)
            raw = self.download()
            valid, warnings = self.validate(raw)
            del raw
            if warnings:
                logger.warning("[%s] Validation warnings: %s", self.name, warnings[:5])
            normalised = self.normalize(valid)
            del valid
            if not normalised:
                return ConnectorResult(
                    success=False,
                    error=f"Connector '{self.name}' returned 0 valid records.",
                )

            schema = self.extract_metadata(normalised)
            score, stats = self.calculate_quality(normalised)
            hash_val = self._compute_hash(normalised)
            approx_bytes = sum(len(json.dumps(r, default=str).encode("utf-8")) for r in normalised[:100])
            if len(normalised) > 100:
                approx_bytes = int(approx_bytes * (len(normalised) / 100))

            logger.info("[%s] Sync complete. %d records. Quality: %.1f", self.name, len(normalised), score)

            return ConnectorResult(
                success=True,
                records=normalised,
                record_count=len(normalised),
                file_size_bytes=approx_bytes,
                schema_info=schema,
                statistics=stats,
                quality_score=score,
                integrity_hash=f"sha256:{hash_val}",
            )
        except Exception as exc:
            logger.error("[%s] Sync failed: %s", self.name, exc)
            return ConnectorResult(success=False, error=str(exc))
        finally:
            self.close()

    def __del__(self):
        self.close()


# ── Type Inference Utility ────────────────────────────────────────────────────

def _infer_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "float"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "string"


# ── GitHub Connector ──────────────────────────────────────────────────────────

class GitHubConnector(BaseConnector):
    name = "github"
    BASE_URL = "https://api.github.com"

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config)
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = self.config.get("token") or os.environ.get("GITHUB_TOKEN") or ""
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        self.dataset_slug = self.config.get("dataset_slug")

    def _fetch_search(self, query: str, sort: str = "stars", limit: int = 200) -> list[dict]:
        records: list[dict] = []
        per_page = min(100, limit)
        pages = max(1, (limit + per_page - 1) // per_page)
        for page in range(1, pages + 1):
            resp = self._get(
                f"{self.BASE_URL}/search/repositories",
                params={"q": query, "sort": sort, "order": "desc", "per_page": per_page, "page": page},
                headers=self._headers,
            )
            resp.raise_for_status()
            items = resp.json().get("items", [])
            records.extend(items)
            if len(items) < per_page or len(records) >= limit:
                break
            time.sleep(0.4)
        return records[:limit]

    def _fetch_languages(self) -> list[dict]:
        languages = [
            "Python", "JavaScript", "TypeScript", "Go", "Rust",
            "Java", "C++", "C#", "C", "PHP",
            "Ruby", "Swift", "Kotlin", "Dart", "Scala",
        ]
        snapshot = datetime.now(timezone.utc).strftime("%Y-%m")
        results: list[dict] = []
        for lang in languages:
            resp = self._get(
                f"{self.BASE_URL}/search/repositories",
                params={"q": f'language:"{lang}" stars:>10', "per_page": 1},
                headers=self._headers,
            )
            if resp.status_code == 200:
                total_count = int(resp.json().get("total_count", 0))
                results.append(
                    {
                        "language": lang,
                        "year_month": snapshot,
                        "github_repos_over_10_stars": total_count,
                    }
                )
            time.sleep(0.6)
        results.sort(key=lambda r: r["github_repos_over_10_stars"], reverse=True)
        for rank, item in enumerate(results, 1):
            item["rank"] = rank
        return results

    def download(self) -> list[dict]:
        if self.dataset_slug == "github-trending-repos":
            return self._fetch_search("stars:>5000", "stars", 200)
        elif self.dataset_slug == "open-source-ai-frameworks":
            seen: dict = {}
            for q in ("topic:machine-learning stars:>500", "topic:deep-learning stars:>500"):
                for item in self._fetch_search(q, "stars", 100):
                    key = item.get("id") or item.get("full_name")
                    if key is not None and key not in seen:
                        seen[key] = item
                time.sleep(0.4)
            merged = sorted(seen.values(), key=lambda r: r.get("stargazers_count", 0), reverse=True)
            return merged[:200]
        elif self.dataset_slug == "programming-language-rankings":
            return self._fetch_languages()
        return self._fetch_search("stars:>1000", "stars", 100)

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        if not records:
            return [], ["No records downloaded from GitHub."]
        return records, []

    def normalize(self, records: list[dict]) -> list[dict]:
        if self.dataset_slug == "programming-language-rankings":
            return records
        elif self.dataset_slug == "open-source-ai-frameworks":
            return [
                {
                    "name": rec.get("name", ""),
                    "github_repo": rec.get("full_name", ""),
                    "primary_language": rec.get("language") or "Unknown",
                    "stars": rec.get("stargazers_count", 0),
                    "category": "Deep Learning" if "deep-learning" in rec.get("topics", []) else "Machine Learning",
                    "last_release": rec.get("pushed_at", "").split("T")[0] if rec.get("pushed_at") else None,
                    "license": (rec.get("license") or {}).get("spdx_id") if rec.get("license") else None,
                    "docs_url": rec.get("homepage") or rec.get("html_url"),
                }
                for rec in records
                if isinstance(rec, dict) and "name" in rec
            ]
        return [
            {
                "id": rec.get("id"),
                "name": rec.get("name", ""),
                "full_name": rec.get("full_name", ""),
                "description": rec.get("description") or "",
                "language": rec.get("language") or "Unknown",
                "stars": rec.get("stargazers_count", 0),
                "forks": rec.get("forks_count", 0),
                "open_issues": rec.get("open_issues_count", 0),
                "url": rec.get("html_url", ""),
                "created_at": rec.get("created_at", ""),
                "updated_at": rec.get("updated_at", ""),
            }
            for rec in records
            if isinstance(rec, dict) and "id" in rec
        ]


# ── OpenAlex Connector ────────────────────────────────────────────────────────

class OpenAlexConnector(BaseConnector):
    name = "openalex"
    BASE_URL = "https://api.openalex.org"

    def download(self) -> list[dict]:
        records = []
        per_page = 100
        for page in range(1, 6):
            resp = self._get(
                f"{self.BASE_URL}/works",
                params={
                    "filter": "primary_topic.domain.id:domains/3,publication_year:>2022",
                    "sort": "cited_by_count:desc",
                    "per-page": per_page,
                    "page": page,
                    "mailto": "support@omnicore.data",
                },
            )
            if resp.status_code != 200:
                break
            items = resp.json().get("results", [])
            records.extend(items)
            if len(items) < per_page:
                break
            time.sleep(0.3)
        return records

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if r.get("id") and r.get("title")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            authors = [(a.get("author") or {}).get("display_name", "") for a in rec.get("authorships", [])]
            topics = [(rec.get("primary_topic") or {}).get("display_name", "")]
            abstract_inv = rec.get("abstract_inverted_index") or {}

            abstract = ""
            if abstract_inv:
                words = max(max(positions) for positions in abstract_inv.values()) + 1
                abstract_words = [""] * words
                for word, positions in abstract_inv.items():
                    for pos in positions:
                        abstract_words[pos] = word
                abstract = " ".join(abstract_words)

            pdf_url = (rec.get("open_access") or {}).get("oa_url")
            normalised.append(
                {
                    "paper_id": rec.get("id", "").split("/")[-1],
                    "title": rec.get("title", ""),
                    "abstract": abstract,
                    "authors": authors[:5],
                    "categories": topics,
                    "published_date": rec.get("publication_date"),
                    "citation_count": rec.get("cited_by_count", 0),
                    "pdf_url": pdf_url or rec.get("doi"),
                }
            )
        return normalised


# ── AI Research Papers With Code Connector (HF Daily Papers) ──────────────────

class PapersWithCodeConnector(BaseConnector):
    """Fetches daily curated ML/AI papers & linked code repos via Hugging Face Daily Papers API."""

    name = "paperswithcode"
    BASE_URL = "https://huggingface.co/api/daily_papers"

    def download(self) -> list[dict]:
        resp = self._get(self.BASE_URL, params={"limit": 100})
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and isinstance(r.get("paper"), dict) and r["paper"].get("id")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            paper = rec.get("paper") or {}
            authors = [a.get("name", "") for a in paper.get("authors", []) if isinstance(a, dict)]
            normalised.append(
                {
                    "paper_id": paper.get("id", ""),
                    "title": paper.get("title", ""),
                    "arxiv_id": paper.get("id", ""),
                    "summary": (paper.get("summary") or "")[:600],
                    "authors": authors[:5],
                    "upvotes": int(paper.get("upvotes") or 0),
                    "code_url": paper.get("githubRepo") or paper.get("projectPage") or f"https://huggingface.co/papers/{paper.get('id', '')}",
                    "stars": int(paper.get("githubStars") or 0),
                    "published_at": rec.get("publishedAt") or paper.get("publishedAt") or "",
                }
            )
        return normalised


# ── HuggingFace Models Connector ──────────────────────────────────────────────

class HuggingFaceConnector(BaseConnector):
    name = "huggingface"
    BASE_URL = "https://huggingface.co/api"

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config)
        self.dataset_slug = self.config.get("dataset_slug")

    def download(self) -> list[dict]:
        resp = self._get(
            f"{self.BASE_URL}/models",
            params={"limit": 500, "sort": "downloads", "direction": -1},
        )
        resp.raise_for_status()
        return resp.json()

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if r.get("id")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            parts = rec.get("id", "/").split("/", 1)
            author = parts[0] if len(parts) == 2 else ""
            card_data = rec.get("cardData") or {}
            task_cats = card_data.get("task_categories") or []
            task_val = rec.get("pipeline_tag") or (task_cats[0] if isinstance(task_cats, list) and task_cats else "") or ""
            tags = rec.get("tags") or []
            normalised.append(
                {
                    "model_id": rec.get("id", ""),
                    "author": author,
                    "task": task_val,
                    "framework": next((t for t in tags if t in ("pytorch", "tensorflow", "jax", "onnx")), "unknown"),
                    "downloads_last_month": rec.get("downloads", 0),
                    "likes": rec.get("likes", 0),
                    "license": next((t.replace("license:", "") for t in tags if t.startswith("license:")), "unknown"),
                    "tags": [t for t in tags if not t.startswith(("license:", "language:", "dataset:"))],
                    "last_modified": rec.get("lastModified", ""),
                }
            )
        return normalised


# ── NPM Connector ─────────────────────────────────────────────────────────────

class NPMConnector(BaseConnector):
    """Fetches top popular JavaScript/Node.js packages dynamically via the npm registry search API."""

    name = "npm"
    SEARCH_URL = "https://registry.npmjs.org/-/v1/search"

    def download(self) -> list[dict]:
        resp = self._get(
            self.SEARCH_URL,
            params={"text": "boost-exact:false", "popularity": "1.0", "size": 100},
        )
        resp.raise_for_status()
        return resp.json().get("objects", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and isinstance(r.get("package"), dict) and r["package"].get("name")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        sorted_objs = sorted(
            records,
            key=lambda x: (x.get("downloads") or {}).get("weekly", 0),
            reverse=True,
        )
        normalised = []
        for rank, obj in enumerate(sorted_objs, 1):
            pkg = obj.get("package") or {}
            dl = obj.get("downloads") or {}
            links = pkg.get("links") or {}
            publisher = (pkg.get("publisher") or {}).get("username") or ""
            normalised.append(
                {
                    "rank": rank,
                    "name": pkg.get("name", ""),
                    "version": pkg.get("version", ""),
                    "description": pkg.get("description") or "",
                    "weekly_downloads": int(dl.get("weekly") or 0),
                    "monthly_downloads": int(dl.get("monthly") or 0),
                    "license": pkg.get("license") or "",
                    "publisher": publisher,
                    "homepage": links.get("homepage") or links.get("npm") or "",
                }
            )
        return normalised


# ── DockerHub Connector ───────────────────────────────────────────────────────

class DockerHubConnector(BaseConnector):
    name = "dockerhub"
    BASE_URL = "https://hub.docker.com/v2"

    def download(self) -> list[dict]:
        resp = self._get(f"{self.BASE_URL}/repositories/library/", params={"page_size": 100})
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if r.get("name")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "name": rec.get("name", ""),
                "description": rec.get("description") or "",
                "pull_count": rec.get("pull_count", 0),
                "star_count": rec.get("star_count", 0),
                "last_updated": rec.get("last_updated", ""),
            }
            for rec in records
        ]


# ── Open ML Datasets Hub Connector (replaces static TFDS mock) ────────────────

class TensorFlowDatasetsConnector(BaseConnector):
    """Fetches real ML benchmark & open dataset catalog from Hugging Face Datasets Hub API."""

    name = "tensorflow"
    BASE_URL = "https://huggingface.co/api/datasets"

    def download(self) -> list[dict]:
        resp = self._get(
            self.BASE_URL,
            params={"sort": "downloads", "direction": -1, "limit": 250},
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("id")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            tags = rec.get("tags") or []
            tasks = [t.replace("task_categories:", "") for t in tags if t.startswith("task_categories:")]
            license_tag = next((t.replace("license:", "") for t in tags if t.startswith("license:")), "unknown")
            ds_id = rec.get("id", "")
            normalised.append(
                {
                    "name": ds_id,
                    "author": rec.get("author") or "",
                    "category": tasks[0] if tasks else "general",
                    "description": (rec.get("description") or "")[:400],
                    "downloads": int(rec.get("downloads") or 0),
                    "likes": int(rec.get("likes") or 0),
                    "license": license_tag,
                    "homepage": f"https://huggingface.co/datasets/{ds_id}",
                    "last_modified": rec.get("lastModified") or "",
                }
            )
        return normalised


# ── StackOverflow Connector (Live StackExchange Tags API) ─────────────────────

class StackOverflowConnector(BaseConnector):
    """Fetches live Stack Overflow popular technology tags & question volume via StackExchange API."""

    name = "stackoverflow"
    BASE_URL = "https://api.stackexchange.com/2.3/tags"

    def download(self) -> list[dict]:
        records: list[dict] = []
        for page in (1, 2):
            resp = self._get(
                self.BASE_URL,
                params={
                    "order": "desc",
                    "sort": "popular",
                    "site": "stackoverflow",
                    "pagesize": 100,
                    "page": page,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("items", [])
            records.extend(items)
            if len(items) < 100:
                break
        return records

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("name")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "rank": rank,
                "tag_name": rec.get("name", ""),
                "question_count": int(rec.get("count") or 0),
                "has_synonyms": bool(rec.get("has_synonyms")),
                "is_moderator_only": bool(rec.get("is_moderator_only")),
                "is_required": bool(rec.get("is_required")),
            }
            for rank, rec in enumerate(records, 1)
        ]


# ── PyPI Top Packages Connector ───────────────────────────────────────────────

class PyPIConnector(BaseConnector):
    """Top Python packages by monthly PyPI downloads (hugovk public dataset)."""

    name = "pypi"
    BASE_URL = "https://hugovk.github.io/top-pypi-packages/top-pypi-packages-30-days.min.json"

    def download(self) -> list[dict]:
        resp = self._get(self.BASE_URL)
        resp.raise_for_status()
        return resp.json().get("rows", [])[:500]

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("project")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "rank": rank,
                "package": rec.get("project", ""),
                "downloads_30d": int(rec.get("download_count") or 0),
                "pypi_url": f"https://pypi.org/project/{rec.get('project', '')}/",
            }
            for rank, rec in enumerate(records, 1)
        ]


# ── Crates.io Rust Crates Connector ───────────────────────────────────────────

class CratesIOConnector(BaseConnector):
    """Top Rust crates from crates.io API."""

    name = "crates"
    BASE_URL = "https://crates.io/api/v1/crates"

    def download(self) -> list[dict]:
        resp = self._get(
            self.BASE_URL,
            params={"page": 1, "per_page": 100, "sort": "downloads"},
        )
        resp.raise_for_status()
        return resp.json().get("crates", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("name")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "rank": rank,
                "name": rec.get("name", ""),
                "version": rec.get("max_stable_version") or rec.get("newest_version") or "",
                "total_downloads": int(rec.get("downloads") or 0),
                "recent_downloads": int(rec.get("recent_downloads") or 0),
                "description": (rec.get("description") or "").strip(),
                "repository": rec.get("repository") or "",
                "updated_at": rec.get("updated_at") or "",
            }
            for rank, rec in enumerate(records, 1)
        ]


# ── OSV Open Source Security Advisories Connector ─────────────────────────────

class OSVAdvisoriesConnector(BaseConnector):
    """Real-time open-source security advisories from OSV.dev API."""

    name = "osv"
    BASE_URL = "https://api.osv.dev/v1/query"
    CORE_PACKAGES = [
        ("PyPI", "requests"),
        ("PyPI", "urllib3"),
        ("PyPI", "cryptography"),
        ("PyPI", "django"),
        ("PyPI", "flask"),
        ("PyPI", "fastapi"),
        ("PyPI", "pyjwt"),
        ("npm", "lodash"),
        ("npm", "axios"),
        ("npm", "express"),
        ("npm", "next"),
        ("npm", "jsonwebtoken"),
    ]

    def download(self) -> list[dict]:
        records: list[dict] = []
        for ecosystem, pkg_name in self.CORE_PACKAGES:
            resp = self._post(
                self.BASE_URL,
                json_body={"package": {"name": pkg_name, "ecosystem": ecosystem}},
            )
            if resp.status_code != 200:
                continue
            for v in resp.json().get("vulns", [])[:25]:
                v["_ecosystem"] = ecosystem
                v["_package"] = pkg_name
                records.append(v)
        return records

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("id")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            sev = (rec.get("database_specific") or {}).get("severity") or "UNKNOWN"
            normalised.append(
                {
                    "advisory_id": rec.get("id", ""),
                    "ecosystem": rec.get("_ecosystem", ""),
                    "package": rec.get("_package", ""),
                    "summary": (rec.get("summary") or rec.get("details") or "")[:300],
                    "severity": str(sev),
                    "aliases": rec.get("aliases") or [],
                    "published": rec.get("published") or "",
                    "modified": rec.get("modified") or "",
                }
            )
        return normalised


# ── Countries & ISO Codes Connector (Replaces deprecated restcountries.com) ──

class RestCountriesConnector(BaseConnector):
    """Canonical world countries & ISO codes from mledoze/countries + GeoNames countryInfo."""

    name = "restcountries"
    COUNTRIES_URL = "https://raw.githubusercontent.com/mledoze/countries/master/countries.json"
    GEONAMES_INFO_URL = "https://download.geonames.org/export/dump/countryInfo.txt"

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config)
        self.dataset_slug = self.config.get("dataset_slug")

    def download(self) -> list[dict]:
        resp = self._get(self.COUNTRIES_URL)
        resp.raise_for_status()
        countries = resp.json()

        # Enrich population via official GeoNames countryInfo.txt when reachable
        pop_by_iso2: dict[str, int] = {}
        try:
            gi_resp = self._get(self.GEONAMES_INFO_URL)
            if gi_resp.status_code == 200:
                for line in gi_resp.text.splitlines():
                    if not line.strip() or line.startswith("#"):
                        continue
                    cols = line.split("\t")
                    if len(cols) > 7 and cols[0]:
                        try:
                            pop_by_iso2[cols[0]] = int(cols[7] or 0)
                        except ValueError:
                            pass
        except Exception:
            pass

        for c in countries:
            iso2 = c.get("cca2", "")
            if iso2 in pop_by_iso2:
                c["_population"] = pop_by_iso2[iso2]
        return countries

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("cca2") and r.get("name")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        if self.dataset_slug == "country-iso-codes":
            for rec in records:
                idd = rec.get("idd") or {}
                root = idd.get("root", "")
                suffixes = idd.get("suffixes") or [""]
                phone = f"{root}{suffixes[0]}" if root and suffixes else ""
                tld_list = rec.get("tld") or []
                normalised.append(
                    {
                        "iso_alpha2": rec.get("cca2", ""),
                        "iso_alpha3": rec.get("cca3", ""),
                        "iso_numeric": rec.get("ccn3", ""),
                        "name": (rec.get("name") or {}).get("common", ""),
                        "dialing_code": phone,
                        "tld": tld_list[0] if tld_list else "",
                        "un_member": bool(rec.get("unMember")),
                        "continent": rec.get("region", ""),
                    }
                )
            return normalised

        for rec in records:
            name_info = rec.get("name") or {}
            native_dict = name_info.get("native") or {}
            native_name = next(iter(native_dict.values()), {}).get("common", "") if native_dict else ""
            capitals = rec.get("capital") or []
            latlng = rec.get("latlng") or []
            currencies = list((rec.get("currencies") or {}).keys())
            idd = rec.get("idd") or {}
            root = idd.get("root", "")
            suffixes = idd.get("suffixes") or [""]
            phone = f"{root}{suffixes[0]}" if root and suffixes else ""
            langs = list((rec.get("languages") or {}).values())

            normalised.append(
                {
                    "iso2": rec.get("cca2", ""),
                    "iso3": rec.get("cca3", ""),
                    "name": name_info.get("common", ""),
                    "native_name": native_name,
                    "capital": capitals[0] if capitals else "",
                    "continent": rec.get("region", ""),
                    "region": rec.get("subregion", ""),
                    "population": int(rec.get("_population") or 0),
                    "area_km2": float(rec.get("area") or 0.0),
                    "latitude": float(latlng[0]) if len(latlng) > 0 else 0.0,
                    "longitude": float(latlng[1]) if len(latlng) > 1 else 0.0,
                    "currency_code": currencies[0] if currencies else "",
                    "phone_code": phone,
                    "languages": langs,
                    "flag_emoji": rec.get("flag", ""),
                }
            )
        return normalised


# ── OurAirports Connector ─────────────────────────────────────────────────────

class OurAirportsConnector(BaseConnector):
    name = "ourairports"

    def download(self) -> list[dict]:
        resp = self._get("https://davidmegginson.github.io/ourairports-data/airports.csv")
        resp.raise_for_status()
        content = resp.content.decode("utf-8")
        return list(csv.DictReader(io.StringIO(content)))

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if r.get("id")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            if rec.get("type") == "closed":
                continue
            try:
                lat = float(rec.get("latitude_deg", 0) or 0)
                lon = float(rec.get("longitude_deg", 0) or 0)
                elev = int(rec.get("elevation_ft", 0) or 0)
            except ValueError:
                lat, lon, elev = 0.0, 0.0, 0

            normalised.append(
                {
                    "id": rec.get("id", ""),
                    "iata_code": rec.get("iata_code", ""),
                    "icao_code": rec.get("ident", ""),
                    "name": rec.get("name", ""),
                    "type": rec.get("type", ""),
                    "latitude": lat,
                    "longitude": lon,
                    "elevation_ft": elev,
                    "country_code": rec.get("iso_country", ""),
                    "municipality": rec.get("municipality", ""),
                    "scheduled_service": rec.get("scheduled_service", "") == "yes",
                }
            )
        return normalised


# ── GeoNames Connector ────────────────────────────────────────────────────────

class GeoNamesConnector(BaseConnector):
    name = "geonames"

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config)
        self.dataset_slug = self.config.get("dataset_slug")

    def download(self) -> list[Any]:
        if self.dataset_slug == "world-cities":
            resp = self._get("https://download.geonames.org/export/dump/cities15000.zip")
            resp.raise_for_status()
            z = zipfile.ZipFile(io.BytesIO(resp.content))
            txt_data = z.read("cities15000.txt").decode("utf-8")
            return [line.split("\t") for line in txt_data.splitlines() if len(line.split("\t")) >= 19]
        elif self.dataset_slug == "world-timezones":
            resp = self._get("https://download.geonames.org/export/dump/timeZones.txt")
            resp.raise_for_status()
            lines = resp.content.decode("utf-8").splitlines()
            return [line.split("\t") for line in lines[1:]] if len(lines) > 1 else []
        elif self.dataset_slug == "world-boundaries":
            resp = self._get("https://download.geonames.org/export/dump/admin1CodesASCII.txt")
            resp.raise_for_status()
            lines = resp.content.decode("utf-8").splitlines()
            return [line.split("\t") for line in lines]
        return []

    def validate(self, records: list[Any]) -> tuple[list[Any], list[str]]:
        return [r for r in records if r], []

    def normalize(self, records: list[Any]) -> list[dict]:
        normalised = []
        if self.dataset_slug == "world-cities":
            for parts in records:
                try:
                    pop = int(parts[14] or 0)
                    lat = float(parts[4] or 0.0)
                    lon = float(parts[5] or 0.0)
                    elev = int(parts[15] or 0) if parts[15] else None
                except ValueError:
                    pop, lat, lon, elev = 0, 0.0, 0.0, None
                normalised.append(
                    {
                        "geoname_id": parts[0],
                        "name": parts[1],
                        "ascii_name": parts[2],
                        "country_code": parts[8],
                        "admin1": parts[10],
                        "admin2": parts[11],
                        "population": pop,
                        "latitude": lat,
                        "longitude": lon,
                        "elevation_m": elev,
                        "timezone": parts[17],
                    }
                )
        elif self.dataset_slug == "world-timezones":
            for parts in records:
                if len(parts) >= 4:
                    try:
                        utc_std = float(parts[2])
                        utc_dst = float(parts[3])
                    except (ValueError, TypeError):
                        utc_std, utc_dst = 0.0, 0.0
                    normalised.append(
                        {
                            "timezone_id": parts[1],
                            "country_code": parts[0],
                            "utc_offset_standard": utc_std,
                            "utc_offset_dst": utc_dst,
                            "uses_dst": (utc_std != utc_dst),
                        }
                    )
        elif self.dataset_slug == "world-boundaries":
            for parts in records:
                if len(parts) >= 4:
                    cc = parts[0].split(".")[0] if parts[0] else ""
                    normalised.append(
                        {
                            "geoname_id": parts[3],
                            "code": parts[0],
                            "name": parts[1],
                            "ascii_name": parts[2],
                            "country_code": cc,
                            "level": "admin1",
                        }
                    )
        return normalised


# ── USGS Global Earthquakes Connector ─────────────────────────────────────────

class USGSEarthquakesConnector(BaseConnector):
    """Real-time past-30-days M2.5+ global earthquakes from USGS GeoJSON feed."""

    name = "usgs-earthquakes"
    BASE_URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_month.geojson"

    def download(self) -> list[dict]:
        resp = self._get(self.BASE_URL)
        resp.raise_for_status()
        return resp.json().get("features", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("id") and isinstance(r.get("properties"), dict)]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for feat in records:
            props = feat.get("properties") or {}
            coords = (feat.get("geometry") or {}).get("coordinates") or []
            ts_ms = props.get("time")
            iso_ts = (
                datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                if ts_ms
                else None
            )
            normalised.append(
                {
                    "event_id": str(feat.get("id", "")),
                    "magnitude": props.get("mag"),
                    "place": props.get("place") or "",
                    "event_time": iso_ts,
                    "longitude": float(coords[0]) if len(coords) > 0 else None,
                    "latitude": float(coords[1]) if len(coords) > 1 else None,
                    "depth_km": float(coords[2]) if len(coords) > 2 else None,
                    "tsunami_alert": bool(props.get("tsunami")),
                    "alert_level": props.get("alert") or "none",
                    "url": props.get("url") or "",
                }
            )
        return normalised


# ── World Bank Connector ──────────────────────────────────────────────────────

WORLDBANK_SLUG_INDICATORS = {
    "world-population-health": "SP.POP.TOTL",
    "global-gdp-indicators": "NY.GDP.MKTP.CD",
    "global-inflation-rates": "FP.CPI.TOTL.ZG",
}


class WorldBankConnector(BaseConnector):
    """Fetches World Development Indicators from the World Bank API."""

    name = "worldbank"
    BASE_URL = "https://api.worldbank.org/v2"

    def __init__(self, indicator: Optional[str] = None, years: str = "2010:2024", config: Optional[dict] = None):
        super().__init__(config)
        slug = self.config.get("dataset_slug", "")
        self.indicator = indicator or self.config.get("indicator") or WORLDBANK_SLUG_INDICATORS.get(slug, "SP.POP.TOTL")
        self.years = years

    def download(self) -> list[dict]:
        records = []
        page = 1
        while page <= 8:
            resp = self._get(
                f"{self.BASE_URL}/country/all/indicator/{self.indicator}",
                params={"format": "json", "per_page": 500, "page": page, "date": self.years},
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, list) or len(payload) < 2:
                break
            data = payload[1] or []
            records.extend(data)
            if len(data) < 500:
                break
            page += 1
        return records

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if r.get("value") is not None and (r.get("country") or {}).get("id")]
        skipped = len(records) - len(valid)
        warnings = [f"Skipped {skipped} null-value records."] if skipped else []
        return valid, warnings

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "country_code": rec.get("countryiso3code", ""),
                "country_name": (rec.get("country") or {}).get("value", ""),
                "year": int(rec.get("date", 0)),
                "indicator": (rec.get("indicator") or {}).get("id", ""),
                "value": float(rec.get("value")),
            }
            for rec in records
        ]


from healthcare_connectors import (  # noqa: E402
    DiseaseShConnector,
    HFMedicalDatasetConnector,
    HospitalConnector,
    OurWorldInDataConnector,
    WHOConnector,
    WorldBankHealthConnector,
)
from electronics_connectors import (  # noqa: E402
    ArduinoLibrariesConnector,
    ElectronicComponentsConnector,
    IoTDeviceConnector,
    RaspberryPiProjectsConnector,
    SemiconductorMarketConnector,
)
from sports_connectors import (  # noqa: E402
    AthleticsRecordsConnector,
    FifaRankingsConnector,
    IplStatsConnector,
    NbaStatsConnector,
    OlympicHistoryConnector,
)
from economics_connectors import USTreasuryRatesConnector  # noqa: E402
from phase3_connectors import (  # noqa: E402
    CisaKevConnector,
    EuropePmcConnector,
    FrankfurterFxConnector,
    OpenFdaRecallsConnector,
    OpenMeteoWeatherConnector,
    SpaceLaunchesConnector,
)
from phase4_connectors import (  # noqa: E402
    ArxivPhysicsConnector,
    CelesTrakWeatherConnector,
    CirclCveConnector,
    ClinicalTrialsConnector,
    CoinGeckoMarketsConnector,
    CoinPaprikaConnector,
    CrossrefFundersConnector,
    DoajJournalsConnector,
    EpssScoresConnector,
    F1ConstructorStandingsConnector,
    F1DriverStandingsConnector,
    FedRegisterAgenciesConnector,
    FedRegisterDocsConnector,
    GbifSpeciesConnector,
    GitHubAdvisoriesConnector,
    GitHubIoTReposConnector,
    GitHubLlmReposConnector,
    GitHubNpmAdvisoriesConnector,
    GitHubPipAdvisoriesConnector,
    GitHubRoboticsReposConnector,
    GitHubSecurityToolsConnector,
    HipolabsUniversitiesConnector,
    HomebrewFormulaeConnector,
    JsrPackagesConnector,
    NagerGbHolidaysConnector,
    NagerUsHolidaysConnector,
    NasaCadConnector,
    NasaEonetConnector,
    NasaExoplanetsConnector,
    NasaSbdbConnector,
    NoaaCo2Connector,
    NoaaGeomagneticKpConnector,
    NoaaSolarCycleConnector,
    NvdCveConnector,
    Nyc311Connector,
    OpenAlexAuthorsConnector,
    OpenAlexConceptsConnector,
    OpenAlexInstitutionsConnector,
    OpenAlexSourcesConnector,
    OpenBreweryConnector,
    OpenFdaEventsConnector,
    OpenMeteoAirQualityConnector,
    OpenMeteoFloodConnector,
    OpenMeteoMarineConnector,
    OpenMeteoUvOzoneConnector,
    PackagistPopularConnector,
    SpaceDevsAstronautsConnector,
    SpaceDevsPastLaunchesConnector,
    SpaceDevsStationsConnector,
    TreasuryAvgRatesConnector,
    TreasuryGoldReserveConnector,
    TreasuryPublicDebtConnector,
    UkCarbonIntensityConnector,
    WorldBankInternetConnector,
    WorldBankRenewablesConnector,
)

CONNECTOR_MAP: dict[str, type[BaseConnector]] = {
    # Healthcare
    "who": WHOConnector,
    "worldbank-health": WorldBankHealthConnector,
    "disease-sh": DiseaseShConnector,
    "hf-medical": HFMedicalDatasetConnector,
    "hospitals": HospitalConnector,
    "owid": OurWorldInDataConnector,
    "clinicaltrials": ClinicalTrialsConnector,
    "openfda-events": OpenFdaEventsConnector,
    # Information Technology
    "github": GitHubConnector,
    "openalex": OpenAlexConnector,
    "paperswithcode": PapersWithCodeConnector,
    "huggingface": HuggingFaceConnector,
    "npm": NPMConnector,
    "dockerhub": DockerHubConnector,
    "tensorflow": TensorFlowDatasetsConnector,
    "stackoverflow": StackOverflowConnector,
    "pypi": PyPIConnector,
    "crates": CratesIOConnector,
    "osv": OSVAdvisoriesConnector,
    "jsr-packages": JsrPackagesConnector,
    "homebrew-formulae": HomebrewFormulaeConnector,
    "packagist-popular": PackagistPopularConnector,
    "gh-llm-repos": GitHubLlmReposConnector,
    # Geography & Earth
    "worldbank": WorldBankConnector,
    "restcountries": RestCountriesConnector,
    "geonames": GeoNamesConnector,
    "ourairports": OurAirportsConnector,
    "usgs-earthquakes": USGSEarthquakesConnector,
    "swpc-kp": NoaaGeomagneticKpConnector,
    "openbrewery": OpenBreweryConnector,
    "nager-holidays-gb": NagerGbHolidaysConnector,
    # Electronics & Hardware
    "iot-devices": IoTDeviceConnector,
    "arduino-libs": ArduinoLibrariesConnector,
    "raspi-projects": RaspberryPiProjectsConnector,
    "electronic-components": ElectronicComponentsConnector,
    "semiconductor-market": SemiconductorMarketConnector,
    "gh-iot-repos": GitHubIoTReposConnector,
    "gh-robotics-repos": GitHubRoboticsReposConnector,
    # Sports
    "fifa-rankings": FifaRankingsConnector,
    "olympics-history": OlympicHistoryConnector,
    "ipl-stats": IplStatsConnector,
    "nba-stats": NbaStatsConnector,
    "athletics-records": AthleticsRecordsConnector,
    "f1-drivers": F1DriverStandingsConnector,
    "f1-constructors": F1ConstructorStandingsConnector,
    # Economics & Finance
    "treasury-rates": USTreasuryRatesConnector,
    "frankfurter-fx": FrankfurterFxConnector,
    "coingecko-mkts": CoinGeckoMarketsConnector,
    "coinpaprika": CoinPaprikaConnector,
    "treasury-avg": TreasuryAvgRatesConnector,
    "treasury-gold": TreasuryGoldReserveConnector,
    # Update 2 Phase 3 Scale-Up
    "cisa-kev": CisaKevConnector,
    "open-meteo": OpenMeteoWeatherConnector,
    "space-launches": SpaceLaunchesConnector,
    "openfda-recalls": OpenFdaRecallsConnector,
    "europepmc": EuropePmcConnector,
    # Cybersecurity (Update 4 Phase 2)
    "nvd-cves": NvdCveConnector,
    "epss-scores": EpssScoresConnector,
    "circl-cves": CirclCveConnector,
    "gh-advisories": GitHubAdvisoriesConnector,
    "gh-advisories-npm": GitHubNpmAdvisoriesConnector,
    "gh-advisories-pip": GitHubPipAdvisoriesConnector,
    "gh-security-repos": GitHubSecurityToolsConnector,
    # Climate & Environment (Update 4 Phase 2)
    "nasa-eonet": NasaEonetConnector,
    "noaa-co2": NoaaCo2Connector,
    "open-meteo-aqi": OpenMeteoAirQualityConnector,
    "open-meteo-uv": OpenMeteoUvOzoneConnector,
    "open-meteo-marine": OpenMeteoMarineConnector,
    "open-meteo-flood": OpenMeteoFloodConnector,
    "uk-carbon": UkCarbonIntensityConnector,
    "gbif-species": GbifSpeciesConnector,
    # Space & Astronomy (Update 4 Phase 2)
    "nasa-exoplanets": NasaExoplanetsConnector,
    "nasa-sbdb": NasaSbdbConnector,
    "nasa-cad": NasaCadConnector,
    "spacedevs-past": SpaceDevsPastLaunchesConnector,
    "spacedevs-astro": SpaceDevsAstronautsConnector,
    "spacedevs-stations": SpaceDevsStationsConnector,
    "celestrak-weather": CelesTrakWeatherConnector,
    "swpc-solar": NoaaSolarCycleConnector,
    # Education & Research (Update 4 Phase 2)
    "hipolabs-unis": HipolabsUniversitiesConnector,
    "openalex-inst": OpenAlexInstitutionsConnector,
    "openalex-authors": OpenAlexAuthorsConnector,
    "openalex-sources": OpenAlexSourcesConnector,
    "openalex-concepts": OpenAlexConceptsConnector,
    "crossref-funders": CrossrefFundersConnector,
    "doaj-journals": DoajJournalsConnector,
    "arxiv-physics": ArxivPhysicsConnector,
    # Government & Public Data (Update 4 Phase 2)
    "fed-register": FedRegisterDocsConnector,
    "fed-agencies": FedRegisterAgenciesConnector,
    "treasury-debt": TreasuryPublicDebtConnector,
    "nager-holidays": NagerUsHolidaysConnector,
    "nyc-311": Nyc311Connector,
    "wb-internet": WorldBankInternetConnector,
    "wb-renewables": WorldBankRenewablesConnector,
}


def get_connector(connector_name: str, config: Optional[dict] = None) -> Optional[BaseConnector]:
    """Instantiate a connector by name."""
    cls = CONNECTOR_MAP.get(connector_name)
    if cls is None:
        return None
    return cls(config=config or {})
