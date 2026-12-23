"""
OmniCore — URL-to-API Lightweight Extractor (/api/v1/my-datasets/*)
Legal public surface-data extractor with strict SSRF defense, robots.txt compliance,
login/CAPTCHA/paywall refusal, AI/CSS schema extraction, Parquet serialization via
2-way StorageProvider, and tenant-isolated REST API serving.
"""
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
from typing import Any, Optional
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
import httpx
import pandas as pd
from pydantic import BaseModel, Field
import pyarrow.parquet as pq
from sqlalchemy.orm import Session

from acquisition import _clean_records, _detect_schema
from ai_router import ai_router
from auth import get_current_session_user, get_current_user, record_audit_event
from config import settings
from database import get_db
from models import CustomDataset, UsageStat, User, _iso_utc
from rate_limit import get_client_ip, limiter
from storage import storage_manager
from utils import Timer, paginate, success_response, utcnow

logger = logging.getLogger("omnicore.url_extractor")

router = APIRouter(prefix="/my-datasets", tags=["URL-to-API Custom Datasets"])

_ALLOWED_PORTS = {None, 80, 443, 8080, 8443}
_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "metadata", "ip6-localhost"}
_CHALLENGE_MARKERS = (
    "verify you are human",
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
    "hcaptcha",
    "attention required! | cloudflare",
    "checking your browser before accessing",
)


class ExtractionBlockedError(HTTPException):
    """Explicit client-safe error when target cannot be legally or safely fetched."""


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str.split("%")[0])
        return bool(
            ip_obj.is_global
            and not ip_obj.is_private
            and not ip_obj.is_loopback
            and not ip_obj.is_link_local
            and not ip_obj.is_multicast
            and not ip_obj.is_reserved
            and not ip_obj.is_unspecified
        )
    except ValueError:
        return False


def validate_public_http_url(raw_url: str) -> str:
    """Strictly validate URL scheme, host, port, and DNS resolution against SSRF."""
    url = (raw_url or "").strip()
    if not url or len(url) > 2048:
        raise HTTPException(status_code=400, detail="URL must be between 1 and 2048 characters.")

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http:// and https:// URLs are supported.")
    if not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Invalid URL host or forbidden credentials.")
    try:
        port = parsed.port
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid URL port.")
    if port not in _ALLOWED_PORTS:
        raise HTTPException(status_code=400, detail="Unsupported port in URL.")

    host_lower = parsed.hostname.lower().rstrip(".")
    if host_lower in _BLOCKED_HOSTS or host_lower.endswith((".local", ".internal", ".localhost")):
        raise HTTPException(status_code=400, detail="Internal or localhost URLs are blocked.")

    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        raise HTTPException(status_code=400, detail="Could not resolve target hostname.")

    resolved_ips = {info[4][0] for info in infos if info and info[4]}
    if not resolved_ips:
        raise HTTPException(status_code=400, detail="Target hostname did not resolve to any IP.")
    for ip_addr in resolved_ips:
        if not _is_public_ip(ip_addr):
            raise HTTPException(
                status_code=400,
                detail="Target URL resolves to a private or reserved IP address (SSRF blocked).",
            )
    return url


def _check_robots_txt(client: httpx.Client, url: str) -> None:
    """Respect site robots.txt policy for OmniCoreBot."""
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        resp = client.get(robots_url, timeout=4.0)
        if resp.status_code == 200 and resp.text:
            rp = RobotFileParser()
            rp.parse(resp.text.splitlines()[:2000])
            if not rp.can_fetch("OmniCoreBot", url) or not rp.can_fetch("*", url):
                raise ExtractionBlockedError(
                    status_code=403,
                    detail="Target website disallows automated extraction in robots.txt.",
                )
    except ExtractionBlockedError:
        raise
    except Exception:
        # Missing or unreachable robots.txt does not block public surface reading
        return


def safe_fetch_public_surface(url: str) -> tuple[bytes, str]:
    """
    Fetch public HTTP(S) content with SSRF redirect checks, size limit,
    robots.txt check, and login/anti-bot refusal.
    """
    current_url = validate_public_http_url(url)
    headers = {"User-Agent": "OmniCoreBot/2.0 (Legal Public Surface Extractor)"}

    with httpx.Client(
        timeout=settings.EXTRACTOR_TIMEOUT_SECONDS,
        follow_redirects=False,
        headers=headers,
    ) as client:
        _check_robots_txt(client, current_url)

        for _hop in range(4):
            current_url = validate_public_http_url(current_url)
            resp = client.get(current_url)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    break
                current_url = urljoin(current_url, loc)
                continue
            break
        else:
            raise HTTPException(status_code=400, detail="Too many redirects from target URL.")

        if resp.status_code in (401, 403):
            raise ExtractionBlockedError(
                status_code=422,
                detail="Target URL restricts access (HTTP 401/403). OmniCore only extracts publicly accessible surface data.",
            )
        if resp.status_code == 429 or resp.headers.get("cf-mitigated"):
            raise ExtractionBlockedError(
                status_code=422,
                detail="Target site enforces anti-bot or rate-limit protection; cannot extract.",
            )
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=422,
                detail=f"Target website returned HTTP {resp.status_code}.",
            )

        content = resp.content[: settings.EXTRACTOR_MAX_BYTES + 1]
        if len(content) > settings.EXTRACTOR_MAX_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Target page exceeds the maximum extraction size limit (3 MB).",
            )

        content_type = (resp.headers.get("content-type") or "").lower()
        sample_lower = content[:8000].decode("utf-8", errors="ignore").lower()
        if any(marker in sample_lower for marker in _CHALLENGE_MARKERS):
            raise ExtractionBlockedError(
                status_code=422,
                detail="Target page presents a CAPTCHA or bot-verification gate; OmniCore refuses anti-bot bypasses.",
            )

        return content, content_type


def _norm_key(raw: str, idx: int) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", (raw or "").strip().lower()).strip("_")
    return cleaned[:64] or f"col_{idx}"


def _extract_json_records(text: str) -> list[dict]:
    data = json.loads(text)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = None
        for k in ("data", "items", "results", "records", "entries", "rows"):
            if isinstance(data.get(k), list):
                items = data[k]
                break
        if items is None:
            items = [data]
    else:
        return []

    records = []
    for item in items[:1000]:
        if isinstance(item, dict):
            flat = {}
            for k, v in item.items():
                flat[str(k)] = v if isinstance(v, (str, int, float, bool)) or v is None else json.dumps(v)
            records.append(flat)
    return records


def _extract_rss_atom(text: str) -> list[dict]:
    # Strip DTD/ENTITY declarations safely before parsing XML
    safe_xml = re.sub(r"<!DOCTYPE[^>]*>", "", text, flags=re.IGNORECASE)
    safe_xml = re.sub(r"<!ENTITY[^>]*>", "", safe_xml, flags=re.IGNORECASE)
    root = ET.fromstring(safe_xml)
    records = []
    for tag_name in ("item", "{http://www.w3.org/2005/Atom}entry", "entry"):
        for node in root.findall(f".//{tag_name}")[:500]:
            rec: dict[str, Any] = {}
            for child in list(node):
                local = child.tag.split("}")[-1].lower()
                val = (child.text or "").strip()
                if not val and child.attrib.get("href"):
                    val = child.attrib["href"]
                if val:
                    rec[local] = val[:1000]
            if rec:
                records.append(rec)
    return records


def _extract_html_tables(soup: BeautifulSoup) -> list[dict]:
    best_rows: list[dict] = []
    for table in soup.find_all("table"):
        tr_list = table.find_all("tr")
        if len(tr_list) < 2:
            continue

        header_cells = tr_list[0].find_all(["th", "td"])
        headers = [_norm_key(c.get_text(" ", strip=True), idx) for idx, c in enumerate(header_cells)]
        if len(headers) < 2:
            continue

        rows = []
        for tr in tr_list[1:1001]:
            cells = tr.find_all(["td", "th"])
            if not cells:
                continue
            row = {}
            for i, col_name in enumerate(headers):
                row[col_name] = cells[i].get_text(" ", strip=True) if i < len(cells) else None
            if any(v for v in row.values()):
                rows.append(row)

        if len(rows) > len(best_rows):
            best_rows = rows
    return best_rows


def _extract_json_ld(soup: BeautifulSoup) -> list[dict]:
    records = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        candidates = obj if isinstance(obj, list) else (obj.get("@graph", [obj]) if isinstance(obj, dict) else [])
        for item in candidates:
            if isinstance(item, dict):
                flat = {}
                for k, v in item.items():
                    if k.startswith("@"):
                        flat[k.lstrip("@")] = str(v)[:200]
                    elif isinstance(v, (str, int, float, bool)) or v is None:
                        flat[k] = v
                if len(flat) >= 2:
                    records.append(flat)
    return records


def _extract_with_selector_spec(soup: BeautifulSoup, spec: dict) -> list[dict]:
    item_sel = (spec or {}).get("item_selector")
    fields = (spec or {}).get("fields") or {}
    if not item_sel or not isinstance(fields, dict):
        return []
    records = []
    for el in soup.select(item_sel)[:500]:
        rec: dict[str, Any] = {}
        for col, sel in fields.items():
            if not isinstance(sel, str):
                continue
            target = el.select_one(sel) if sel != "." else el
            if target is None:
                rec[col] = None
            elif col.endswith("_url") or col == "url" or col == "link":
                rec[col] = target.get("href") or target.get_text(" ", strip=True)
            else:
                rec[col] = target.get_text(" ", strip=True)
        if any(v for v in rec.values()):
            records.append(rec)
    return records


async def _infer_css_spec_via_ai(html_text: str, prompt: str) -> Optional[dict]:
    if not ai_router.is_configured():
        return None
    soup = BeautifulSoup(html_text[:80_000], "html.parser")
    for tag in soup(["script", "style", "svg", "noscript"]):
        tag.decompose()
    outline = str(soup.body or soup)[:6000]
    messages = [
        {
            "role": "system",
            "content": (
                "Generate a compact JSON CSS extraction rule from trimmed public HTML. "
                'Return ONLY JSON matching {"item_selector": "...", "fields": {"col_name": "css_selector"}}.'
            ),
        },
        {
            "role": "user",
            "content": f"Goal: {prompt[:200]}\nHTML outline:\n{outline}",
        },
    ]
    try:
        raw = await ai_router.achat(messages, temperature=0.1, max_tokens=500)
        stripped = raw.strip()
        if stripped.startswith("```"):
            lines = stripped.splitlines()
            stripped = "\n".join(lines[1:-1]).strip()
        parsed = json.loads(stripped)
        if isinstance(parsed, dict) and parsed.get("item_selector") and isinstance(parsed.get("fields"), dict):
            return parsed
    except Exception as exc:
        logger.warning("AI selector generation fallback: %s", exc)
    return None


def _extract_semantic_fallback(soup: BeautifulSoup) -> list[dict]:
    """Extract repeating articles/cards or links when page contains no table."""
    records = []
    articles = soup.find_all("article")
    if articles:
        for idx, art in enumerate(articles[:200], 1):
            heading = art.find(["h1", "h2", "h3", "h4"])
            link = art.find("a", href=True)
            text = art.get_text(" ", strip=True)
            records.append(
                {
                    "index": idx,
                    "title": heading.get_text(" ", strip=True) if heading else text[:80],
                    "url": link["href"] if link else None,
                    "summary": text[:300],
                }
            )
        return records

    # Fallback: structured list links with non-trivial labels
    seen = set()
    for a in soup.find_all("a", href=True):
        label = a.get_text(" ", strip=True)
        href = a["href"]
        if len(label) >= 6 and href not in seen and not href.startswith(("#", "javascript:")):
            seen.add(href)
            records.append({"title": label[:180], "url": href[:500]})
        if len(records) >= 200:
            break
    return records


def _find_local_browser() -> Optional[str]:
    """Locate an installed Chromium-based browser on the user's PC for Desktop-only JS rendering."""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for c in candidates:
        if Path(c).exists():
            return c
    for cmd in ("msedge", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(cmd)
        if found:
            return found
    return None


def _render_dynamic_dom(url: str) -> str:
    """
    Desktop-only headless DOM renderer using the user's local browser RAM.
    Respects SSRF checks and robots.txt (validated prior to call) and refuses challenge pages.
    """
    # 1. Try Playwright if installed locally
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(user_agent="OmniCoreDesktop/2.0 (Legal Public Extractor)")
                page.goto(url, wait_until="networkidle", timeout=15000)
                return page.content()
            finally:
                browser.close()
    except ImportError:
        pass
    except Exception as exc:
        logger.warning("Playwright dynamic render fallback to local browser CLI: %s", exc)

    # 2. Fall back cleanly to system Edge / Chrome headless dump-dom (zero binary bloat)
    browser_exe = _find_local_browser()
    if not browser_exe:
        raise ExtractionBlockedError(
            status_code=422,
            detail="No local Chromium/Edge browser found for dynamic rendering on this PC.",
        )

    cmd = [
        browser_exe,
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--virtual-time-budget=3500",
        "--dump-dom",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Local dynamic page render timed out.")

    if proc.returncode != 0 or not proc.stdout.strip():
        raise HTTPException(status_code=422, detail="Could not render dynamic page locally.")
    return proc.stdout[: settings.EXTRACTOR_MAX_BYTES]


async def extract_from_url(
    url: str,
    extract_mode: str = "auto",
    prompt: Optional[str] = None,
    selector_spec: Optional[dict] = None,
) -> dict[str, Any]:
    """Safely fetch URL and extract structured records + inferred schema."""
    if extract_mode == "desktop_dynamic":
        if not settings.DESKTOP_MODE:
            raise HTTPException(
                status_code=400,
                detail="Dynamic JS page extraction is disabled on cloud servers. Use the OmniCore PC Desktop App.",
            )
        safe_url = validate_public_http_url(url)
        with httpx.Client(timeout=5.0, headers={"User-Agent": "OmniCoreBot/2.0"}) as client:
            _check_robots_txt(client, safe_url)
        text = _render_dynamic_dom(safe_url)
        sample_lower = text[:8000].lower()
        if any(marker in sample_lower for marker in _CHALLENGE_MARKERS):
            raise ExtractionBlockedError(
                status_code=422,
                detail="Target page presents a CAPTCHA or bot-verification gate; OmniCore refuses anti-bot bypasses.",
            )
        content_type = "text/html"
    else:
        content, content_type = safe_fetch_public_surface(url)
        text = content.decode("utf-8", errors="replace")

    records: list[dict] = []
    used_mode = extract_mode
    resolved_spec = selector_spec

    if extract_mode in ("auto", "json") and ("json" in content_type or text.lstrip().startswith(("[", "{"))):
        try:
            records = _extract_json_records(text)
            if records:
                used_mode = "json"
        except Exception:
            records = []

    if not records and extract_mode in ("auto", "rss_atom") and (
        "xml" in content_type or "<rss" in text[:500].lower() or "<feed" in text[:500].lower()
    ):
        try:
            records = _extract_rss_atom(text)
            if records:
                used_mode = "rss_atom"
        except Exception:
            records = []

    if not records:
        soup = BeautifulSoup(text, "html.parser")
        if resolved_spec:
            records = _extract_with_selector_spec(soup, resolved_spec)
            if records:
                used_mode = "css_ai"
        elif prompt and extract_mode in ("auto", "css_ai"):
            inferred = await _infer_css_spec_via_ai(text, prompt)
            if inferred:
                records = _extract_with_selector_spec(soup, inferred)
                if records:
                    used_mode = "css_ai"
                    resolved_spec = inferred

        if not records and extract_mode in ("auto", "table", "desktop_dynamic"):
            records = _extract_html_tables(soup)
            if records:
                used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "table"

        if not records and extract_mode in ("auto", "json_ld", "desktop_dynamic"):
            records = _extract_json_ld(soup)
            if records:
                used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "json_ld"

        if not records and extract_mode in ("auto", "desktop_dynamic"):
            records = _extract_semantic_fallback(soup)
            if records:
                used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "semantic"

    cleaned = _clean_records(records)
    if not cleaned:
        raise HTTPException(
            status_code=422,
            detail="No structured tables, feeds, or repeating items were detected on that public page.",
        )

    schema_info = _detect_schema(cleaned)
    return {
        "records": cleaned,
        "record_count": len(cleaned),
        "extract_mode": used_mode,
        "selector_spec": resolved_spec,
        "schema": schema_info,
    }


def _slugify(val: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (val or "").lower().strip()).strip("-")
    return slug[:80] or "custom-dataset"


class ExtractPreviewRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2048)
    extract_mode: str = Field("auto", pattern="^(auto|json|table|rss_atom|json_ld|css_ai|desktop_dynamic)$")
    prompt: Optional[str] = Field(None, max_length=300)
    selector_spec: Optional[dict] = None


class ExtractPublishRequest(ExtractPreviewRequest):
    name: str = Field(..., min_length=2, max_length=160)
    slug: Optional[str] = Field(None, min_length=2, max_length=80)


@router.get("/capabilities")
def extractor_capabilities():
    """Report supported extraction modes (unlocks desktop_dynamic only inside PC App)."""
    modes = ["auto", "json", "table", "rss_atom", "json_ld", "css_ai"]
    if settings.DESKTOP_MODE:
        modes.append("desktop_dynamic")
    return success_response(
        data={
            "desktop_mode": settings.DESKTOP_MODE,
            "supported_modes": modes,
        }
    )


@router.post("/preview")
@limiter.limit(settings.RATE_LIMIT_EXTRACTOR)
async def preview_url_extraction(
    request: Request,
    body: ExtractPreviewRequest,
    current_user: User = Depends(get_current_session_user),
):
    """Preview extracted structured records from a public webpage before publishing."""
    with Timer() as t:
        extracted = await extract_from_url(
            body.url,
            extract_mode=body.extract_mode,
            prompt=body.prompt,
            selector_spec=body.selector_spec,
        )
    return success_response(
        data={
            "source_url": body.url,
            "extract_mode": extracted["extract_mode"],
            "selector_spec": extracted["selector_spec"],
            "record_count": extracted["record_count"],
            "schema": extracted["schema"],
            "sample_records": extracted["records"][:20],
        },
        message="Preview extracted from public page surface.",
        execution_time_ms=t.elapsed_ms,
    )


@router.post("/publish")
@limiter.limit(settings.RATE_LIMIT_EXTRACTOR)
async def publish_url_dataset(
    request: Request,
    body: ExtractPublishRequest,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Extract, store as Parquet via 2-way StorageProvider, and publish a tenant-isolated API."""
    slug = _slugify(body.slug or body.name)
    existing = db.query(CustomDataset).filter_by(user_id=current_user.id, slug=slug, is_active=True).first()
    if not existing and not current_user.is_subscription_exempt:
        active_count = db.query(CustomDataset).filter_by(user_id=current_user.id, is_active=True).count()
        if active_count >= settings.FREE_CUSTOM_API_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Free tier allows up to {settings.FREE_CUSTOM_API_LIMIT} custom URL-to-API endpoints.",
            )

    with Timer() as t:
        extracted = await extract_from_url(
            body.url,
            extract_mode=body.extract_mode,
            prompt=body.prompt,
            selector_spec=body.selector_spec,
        )
        df = pd.DataFrame(extracted["records"])
        meta = {
            "slug": slug,
            "owner_id": current_user.id,
            "name": body.name.strip(),
            "source_url": body.url,
            "extract_mode": extracted["extract_mode"],
        }
        upload_report = storage_manager.upload_dataset(
            df,
            category=f"custom_{current_user.id}",
            slug=slug,
            metadata=meta,
            version="latest",
        )

        now = utcnow()
        if existing:
            ds = existing
            ds.name = body.name.strip()
            ds.source_url = body.url
            ds.prompt = body.prompt
            ds.extract_mode = extracted["extract_mode"]
            ds.selector_spec = json.dumps(extracted["selector_spec"]) if extracted["selector_spec"] else None
            ds.schema_info = json.dumps(extracted["schema"])
            ds.record_count = extracted["record_count"]
            ds.file_size_bytes = upload_report.get("file_size_bytes", 0)
            ds.integrity_hash = upload_report.get("sha256")
            ds.mirror_backends = json.dumps(upload_report.get("backends", {}))
            ds.last_extracted_at = now
        else:
            ds = CustomDataset(
                user_id=current_user.id,
                slug=slug,
                name=body.name.strip(),
                source_url=body.url,
                prompt=body.prompt,
                extract_mode=extracted["extract_mode"],
                selector_spec=json.dumps(extracted["selector_spec"]) if extracted["selector_spec"] else None,
                schema_info=json.dumps(extracted["schema"]),
                record_count=extracted["record_count"],
                file_size_bytes=upload_report.get("file_size_bytes", 0),
                integrity_hash=upload_report.get("sha256"),
                mirror_backends=json.dumps(upload_report.get("backends", {})),
                last_extracted_at=now,
            )
            db.add(ds)

        record_audit_event(
            db,
            action="extractor.publish",
            actor_id=current_user.id,
            actor_ip=get_client_ip(request),
            target_type="custom_dataset",
            target_id=slug,
        )
        db.commit()
        db.refresh(ds)

    return success_response(
        data=ds.to_dict(),
        message=f"Custom API ready at /api/v1/my-datasets/{ds.slug}/data",
        execution_time_ms=t.elapsed_ms,
    )


@router.get("")
@router.get("/")
def list_my_datasets(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List custom URL-to-API endpoints belonging strictly to the authenticated user."""
    rows = (
        db.query(CustomDataset)
        .filter_by(user_id=current_user.id, is_active=True)
        .order_by(CustomDataset.created_at.desc())
        .all()
    )
    return success_response(data=[r.to_dict() for r in rows], count=len(rows))


@router.get("/{slug}/data")
@limiter.limit(settings.RATE_LIMIT_API)
def get_my_dataset_data(
    request: Request,
    slug: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Serve paginated data from a user's published custom API (JWT or omni_ API key)."""
    ds = db.query(CustomDataset).filter_by(user_id=current_user.id, slug=slug, is_active=True).first()
    if not ds:
        raise HTTPException(status_code=404, detail="Custom dataset not found.")

    with Timer() as t:
        local_path = storage_manager.download_dataset(
            f"custom_{current_user.id}",
            ds.slug,
            version="latest",
            expected_hash=ds.integrity_hash,
        )
        if not local_path:
            raise HTTPException(status_code=503, detail="Custom dataset unavailable from storage.")

        try:
            pf = pq.ParquetFile(local_path)
            total = pf.metadata.num_rows
            offset, limit = paginate(page, page_size)
            rows_collected = []
            seen = 0
            for rg_idx in range(pf.num_row_groups):
                rg_rows = pf.metadata.row_group(rg_idx).num_rows
                if seen + rg_rows <= offset:
                    seen += rg_rows
                    continue
                table = pf.read_row_group(rg_idx)
                start_in_rg = max(0, offset - seen)
                need = limit - len(rows_collected)
                sliced = table.slice(start_in_rg, need).to_pandas()
                rows_collected.extend(json.loads(sliced.to_json(orient="records", date_format="iso")))
                seen += rg_rows
                if len(rows_collected) >= limit:
                    break
        except Exception as exc:
            logger.error("Error reading custom parquet %s: %s", slug, exc, exc_info=True)
            raise HTTPException(status_code=500, detail="Error reading dataset cache.")

    db.add(
        UsageStat(
            user_id=current_user.id,
            endpoint=f"/api/v1/my-datasets/{slug}/data",
            response_time_ms=t.elapsed_ms,
            status_code=200,
        )
    )
    db.commit()

    return success_response(
        data=rows_collected,
        count=len(rows_collected),
        total=total,
        page=page,
        message=f"Data from custom API '{ds.name}'",
        execution_time_ms=t.elapsed_ms,
    )


@router.post("/{slug}/refresh")
@limiter.limit(settings.RATE_LIMIT_EXTRACTOR)
async def refresh_my_dataset(
    request: Request,
    slug: str,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Re-fetch public URL and update stored Parquet snapshot."""
    ds = db.query(CustomDataset).filter_by(user_id=current_user.id, slug=slug, is_active=True).first()
    if not ds:
        raise HTTPException(status_code=404, detail="Custom dataset not found.")

    spec = json.loads(ds.selector_spec) if ds.selector_spec else None
    extracted = await extract_from_url(ds.source_url, extract_mode=ds.extract_mode, prompt=ds.prompt, selector_spec=spec)
    df = pd.DataFrame(extracted["records"])
    upload_report = storage_manager.upload_dataset(
        df,
        category=f"custom_{current_user.id}",
        slug=ds.slug,
        metadata={"slug": ds.slug, "owner_id": current_user.id, "source_url": ds.source_url},
        version="latest",
    )
    ds.schema_info = json.dumps(extracted["schema"])
    ds.record_count = extracted["record_count"]
    ds.file_size_bytes = upload_report.get("file_size_bytes", 0)
    ds.integrity_hash = upload_report.get("sha256")
    ds.mirror_backends = json.dumps(upload_report.get("backends", {}))
    ds.last_extracted_at = utcnow()
    db.commit()
    db.refresh(ds)
    return success_response(data=ds.to_dict(), message="Custom dataset refreshed.")


@router.delete("/{slug}")
def delete_my_dataset(
    slug: str,
    request: Request,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Deactivate a user's custom URL-to-API endpoint."""
    ds = db.query(CustomDataset).filter_by(user_id=current_user.id, slug=slug, is_active=True).first()
    if not ds:
        raise HTTPException(status_code=404, detail="Custom dataset not found.")
    ds.is_active = False
    record_audit_event(
        db,
        action="extractor.delete",
        actor_id=current_user.id,
        actor_ip=get_client_ip(request),
        target_type="custom_dataset",
        target_id=slug,
    )
    db.commit()
    return success_response(message=f"Deleted custom API '{slug}'.")
