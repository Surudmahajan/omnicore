"""
OmniCore — URL-to-API Structured Extractor (/api/v1/my-datasets/*)
Legal public surface-data extractor with strict SSRF defense, robots.txt compliance,
login/CAPTCHA/paywall refusal, Trafilatura + embedded JSON + repeating card-grid
snapping + pruned-DOM AI extraction, optional Desktop Edge JS escalation, Parquet
serialization via 2-way StorageProvider, and tenant-isolated REST/JSON/CSV serving.
"""
import csv
import io
import ipaddress
import json
import logging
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
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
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
from models import CustomDataset, UsageStat, User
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
        return


def safe_fetch_public_surface(url: str) -> tuple[bytes, str]:
    """
    Fetch public HTTP(S) content with SSRF redirect checks, size limit,
    robots.txt check, and login/anti-bot refusal.
    """
    current_url = validate_public_http_url(url)
    headers = {
        "User-Agent": "OmniCoreBot/2.0 (+https://omnicoreapi.onrender.com; public-data-extractor)",
        "Accept": "text/html,application/xhtml+xml,application/json,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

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


def _flatten_dict(item: dict, *, max_len: int = 500) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for k, v in item.items():
        key = str(k).strip()[:80]
        if not key:
            continue
        if isinstance(v, (str, int, float, bool)) or v is None:
            flat[key] = v[:max_len] if isinstance(v, str) else v
        elif isinstance(v, dict):
            # Flatten one level of small nested dicts cleanly (e.g. price: {amount, currency})
            for sk, sv in list(v.items())[:6]:
                if isinstance(sv, (str, int, float, bool)) or sv is None:
                    flat[f"{key}_{sk}"[:80]] = sv[:max_len] if isinstance(sv, str) else sv
            if not any(fk.startswith(f"{key}_") for fk in flat):
                flat[key] = json.dumps(v, ensure_ascii=False)[:max_len]
        else:
            flat[key] = json.dumps(v, ensure_ascii=False)[:max_len]
    return flat


def _find_best_record_list(node: Any, depth: int = 0) -> list[dict]:
    """Recursively find the richest list of uniform dicts inside nested JSON payloads."""
    if depth > 6:
        return []
    best: list[dict] = []
    if isinstance(node, list):
        dict_items = [x for x in node[:1000] if isinstance(x, dict) and len(x) >= 2]
        if len(dict_items) >= 2:
            best = dict_items
        for item in node[:15]:
            sub = _find_best_record_list(item, depth + 1)
            if len(sub) > len(best):
                best = sub
        return best

    if isinstance(node, dict):
        # Prioritize canonical collection keys first
        for key in ("data", "items", "results", "records", "entries", "rows", "products", "articles", "list"):
            val = node.get(key)
            if isinstance(val, list):
                dict_items = [x for x in val[:1000] if isinstance(x, dict) and len(x) >= 1]
                if len(dict_items) > len(best):
                    best = dict_items
        for val in node.values():
            if isinstance(val, (dict, list)):
                sub = _find_best_record_list(val, depth + 1)
                if len(sub) > len(best):
                    best = sub
    return best


def _extract_json_records(text: str) -> list[dict]:
    data = json.loads(text)
    if isinstance(data, list):
        items = [x for x in data[:1000] if isinstance(x, dict)]
    elif isinstance(data, dict):
        items = _find_best_record_list(data) or [data]
    else:
        return []
    return [_flatten_dict(item) for item in items[:500] if isinstance(item, dict) and item]


def _extract_rss_atom(text: str) -> list[dict]:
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


def _extract_embedded_json(soup: BeautifulSoup) -> list[dict]:
    """Pull structured lists from __NEXT_DATA__, __NUXT__, or application/json script blobs."""
    best: list[dict] = []
    for script in soup.find_all("script"):
        stype = (script.get("type") or "").lower()
        sid = (script.get("id") or "").lower()
        if sid not in ("__next_data__", "__nuxt_data__") and "json" not in stype:
            continue
        if "ld+json" in stype:
            continue
        raw = (script.string or script.get_text() or "").strip()
        if len(raw) < 20 or len(raw) > 1_500_000:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        found = _find_best_record_list(obj)
        if len(found) > len(best):
            best = found
    return [_flatten_dict(item) for item in best[:500]]


def _extract_html_tables(soup: BeautifulSoup) -> list[dict]:
    best_rows: list[dict] = []
    for table in soup.find_all("table"):
        # Skip layout wrapper tables that nest child tables inside themselves
        if table.find("table") is not None:
            continue
        tr_list = table.find_all("tr")
        if len(tr_list) < 2:
            continue

        thead = table.find("thead")
        header_row = (thead.find("tr") if thead else None) or tr_list[0]
        header_cells = header_row.find_all(["th", "td"])
        has_th = bool(header_row.find_all("th"))
        raw_header_texts = [c.get_text(" ", strip=True) for c in header_cells]
        headers = [_norm_key(t, idx) for idx, t in enumerate(raw_header_texts)]
        if len(headers) < 2:
            continue
        # Layout tables without <th> often put whole sentences or empty cells in row 0
        if not has_th and max((len(t) for t in raw_header_texts), default=0) > 45:
            continue

        body_rows = [r for r in tr_list if r is not header_row]
        rows = []
        total_cells = 0
        non_null_cells = 0
        for tr in body_rows[:1000]:
            cells = tr.find_all(["td", "th"])
            if not cells:
                continue
            row = {}
            for i, col_name in enumerate(headers):
                val = cells[i].get_text(" ", strip=True)[:500] if i < len(cells) else None
                val = val if val != "" else None
                total_cells += 1
                if val is not None:
                    non_null_cells += 1
                row[col_name] = val
            if any(v for v in row.values()):
                rows.append(row)

        if not rows:
            continue
        density = non_null_cells / max(1, total_cells)
        if not has_th and density < 0.5:
            continue

        if len(rows) > len(best_rows):
            best_rows = rows
    return best_rows


def _extract_aria_grids(soup: BeautifulSoup) -> list[dict]:
    """Extract ARIA-based tables/grids ([role=table], [role=grid]) common in modern web apps."""
    best_rows: list[dict] = []
    for grid in soup.select('[role="table"], [role="grid"]'):
        row_els = grid.select('[role="row"]')
        if len(row_els) < 2:
            continue
        hdr_cells = row_els[0].select('[role="columnheader"], [role="cell"], [role="gridcell"]')
        if len(hdr_cells) < 2:
            continue
        headers = [_norm_key(c.get_text(" ", strip=True), idx) for idx, c in enumerate(hdr_cells)]
        rows = []
        for row_el in row_els[1:1001]:
            cells = row_el.select('[role="cell"], [role="gridcell"]')
            if not cells:
                continue
            rec = {col: (cells[i].get_text(" ", strip=True)[:500] if i < len(cells) else None) for i, col in enumerate(headers)}
            if any(v for v in rec.values()):
                rows.append(rec)
        if len(rows) > len(best_rows):
            best_rows = rows
    return best_rows


def _extract_dl_specs(soup: BeautifulSoup) -> list[dict]:
    """Extract structured definition lists (<dl><dt><dd>) into key-value records."""
    best_records: list[dict] = []
    for dl in soup.find_all("dl"):
        dts = dl.find_all("dt")
        dds = dl.find_all("dd")
        if len(dts) >= 3 and len(dds) >= 3:
            recs = []
            for dt, dd in zip(dts[:200], dds[:200]):
                k = dt.get_text(" ", strip=True)[:120]
                v = dd.get_text(" ", strip=True)[:500]
                if k and v:
                    recs.append({"field": k, "value": v})
            if len(recs) > len(best_records):
                best_records = recs
    return best_records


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
                    elif isinstance(v, list) and len(v) > 2 and all(isinstance(x, dict) for x in v):
                        # Extract nested ItemList elements directly if present
                        nested = [_flatten_dict(x) for x in v[:200]]
                        if len(nested) > len(records):
                            records = nested
                if len(flat) >= 2 and not records:
                    records.append(flat)
    return records


def _prune_soup_copy(html_text: str) -> BeautifulSoup:
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "svg", "noscript", "nav", "footer", "aside", "template"]):
        tag.decompose()
    for tag in soup.select('[role="navigation"], [role="banner"], [role="contentinfo"], [aria-hidden="true"]'):
        tag.decompose()
    return soup


_VALUE_TOKEN_RE = re.compile(r"([$€£₹]\s?\d[\d,\.]*|\b\d[\d,\.]*\s?(?:%|MB|GB|KB|ms|k|M|B)\b|\b20\d{2}[-/]\d{2}(?:[-/]\d{2})?\b)")


def _extract_repeating_cards(pruned_soup: BeautifulSoup, base_url: str = "") -> list[dict]:
    """
    Crawl4AI-inspired repeating DOM card cluster detector:
    Finds the richest repeating sibling group inside <main>/<body> and pulls
    structured columns (title, metric/price, date, description, url).
    Avoids menu/navbar-only link dumps.
    """
    root = pruned_soup.find("main") or pruned_soup.select_one('[role="main"]') or pruned_soup.body or pruned_soup
    if root is None:
        return []

    best_score = 0.0
    best_items: list[Any] = []

    for parent in root.find_all(["div", "ul", "ol", "section", "tbody"], recursive=True):
        groups: dict[tuple[str, tuple[str, ...]], list[Any]] = {}
        for child in parent.find_all(recursive=False):
            if child.name in ("script", "style", "header", "footer", "nav", "hr", "br"):
                continue
            cls = tuple(sorted((child.get("class") or [])[:2]))
            groups.setdefault((child.name, cls), []).append(child)

        for (_tag, _cls), siblings in groups.items():
            if len(siblings) < 3 or len(siblings) > 400:
                continue
            non_empty = [s for s in siblings if len(s.get_text(" ", strip=True)) >= 20]
            if len(non_empty) < 3:
                continue

            sample = non_empty[:8]
            avg_text_len = sum(len(s.get_text(" ", strip=True)) for s in sample) / len(sample)
            if avg_text_len < 22 or avg_text_len > 3000:
                continue
            has_headings = sum(1 for s in sample if s.find(["h1", "h2", "h3", "h4", "strong"]))
            has_multi_blocks = sum(1 for s in sample if len(s.find_all(["p", "span", "div", "td", "time"])) >= 2)
            # Penalize pure single-anchor menu lists
            only_one_link = sum(
                1 for s in sample
                if s.find("a") and len(s.get_text(" ", strip=True)) <= len(s.find("a").get_text(" ", strip=True)) + 6
            )
            if only_one_link == len(sample) and has_headings == 0 and avg_text_len < 45:
                continue

            score = len(non_empty) * (1.0 + (has_headings / len(sample)) * 2.5 + (has_multi_blocks / len(sample)) * 1.5)
            if score > best_score:
                best_score = score
                best_items = non_empty

    if len(best_items) < 3:
        return []

    records: list[dict] = []
    for card in best_items[:300]:
        heading = card.find(["h1", "h2", "h3", "h4", "strong"])
        link = card.find("a", href=True)
        time_el = card.find("time")
        paras = [p.get_text(" ", strip=True) for p in card.find_all(["p", "li"]) if len(p.get_text(" ", strip=True)) >= 10]
        full_text = card.get_text(" | ", strip=True)

        title = (
            heading.get_text(" ", strip=True)
            if heading
            else (link.get_text(" ", strip=True) if link else full_text.split(" | ")[0])
        )
        if not title:
            continue

        rec: dict[str, Any] = {"title": title[:220]}
        val_match = _VALUE_TOKEN_RE.search(full_text)
        if val_match:
            rec["value"] = val_match.group(0).strip()
        if time_el:
            rec["date"] = time_el.get_text(" ", strip=True)[:80]
        desc = " ".join(p for p in paras if p != title)[:400]
        if not desc:
            remainder = full_text.replace(title, "", 1).strip(" |")
            if remainder:
                desc = remainder[:400]
        if desc:
            rec["details"] = desc
        if link and not link["href"].startswith(("#", "javascript:")):
            rec["url"] = urljoin(base_url, link["href"]) if base_url else link["href"][:500]
        records.append(rec)
    return records


def _extract_trafilatura_structured(html_text: str, url: str = "") -> list[dict]:
    """
    Use open-source Trafilatura on ALREADY-FETCHED HTML (preserving SSRF/robots)
    to extract clean article/documentation JSON sections and metadata.
    """
    try:
        import trafilatura
        raw_json = trafilatura.extract(
            html_text,
            url=url or None,
            output_format="json",
            include_tables=True,
            with_metadata=True,
            include_comments=False,
            deduplicate=True,
        )
    except Exception as exc:
        logger.debug("Trafilatura extraction skipped: %s", exc)
        return []

    if not raw_json:
        return []
    try:
        doc = json.loads(raw_json)
    except Exception:
        return []

    title = (doc.get("title") or "").strip()
    author = (doc.get("author") or "").strip() or None
    date = (doc.get("date") or "").strip() or None
    body_text = (doc.get("raw_text") or doc.get("text") or "").strip()
    if not body_text and not title:
        return []

    paragraphs = [p.strip() for p in re.split(r"\n+", body_text) if len(p.strip()) >= 25]
    if len(paragraphs) >= 2:
        records = []
        for idx, para in enumerate(paragraphs[:120], 1):
            if title and para == title and idx == 1:
                continue
            rec: dict[str, Any] = {
                "section_index": idx,
                "page_title": title[:200] if title else None,
                "content": para[:900],
            }
            if idx == 1 and author:
                rec["author"] = author[:120]
            if idx == 1 and date:
                rec["date"] = date[:60]
            records.append(rec)
        return records

    return [{
        "title": title[:220] if title else None,
        "author": author,
        "date": date,
        "categories": doc.get("categories"),
        "tags": doc.get("tags"),
        "excerpt": (doc.get("excerpt") or "")[:400] or None,
        "content": body_text[:1500] or None,
        "source_url": url or doc.get("source"),
    }]


def _extract_main_sections(pruned_soup: BeautifulSoup) -> list[dict]:
    """Extract heading + content blocks from <main> before resorting to raw links."""
    root = pruned_soup.find("main") or pruned_soup.select_one('[role="main"]') or pruned_soup.body or pruned_soup
    if root is None:
        return []
    records: list[dict] = []
    current_heading = "Overview"
    for el in root.find_all(["h1", "h2", "h3", "p", "li"]):
        if el.name in ("h1", "h2", "h3"):
            t = el.get_text(" ", strip=True)
            if t:
                current_heading = t[:160]
            continue
        txt = el.get_text(" ", strip=True)
        if len(txt) >= 30:
            records.append({"section": current_heading, "content": txt[:600]})
        if len(records) >= 120:
            break
    return records


def _extract_with_selector_spec(soup: BeautifulSoup, spec: dict, base_url: str = "") -> list[dict]:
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
                raw_href = target.get("href") or target.get_text(" ", strip=True)
                rec[col] = urljoin(base_url, raw_href) if base_url and raw_href else raw_href
            else:
                rec[col] = target.get_text(" ", strip=True)[:500]
        if any(v for v in rec.values()):
            records.append(rec)
    return records


def _compact_dom_outline(pruned_soup: BeautifulSoup, limit: int = 8000) -> str:
    """Produce a compact HTML outline stripped of style/class noise so AI sees data regions."""
    root = pruned_soup.find("main") or pruned_soup.select_one('[role="main"]') or pruned_soup.body or pruned_soup
    clone = BeautifulSoup(str(root), "html.parser")
    for tag in clone.find_all(True):
        keep = {}
        if tag.get("id"):
            keep["id"] = tag["id"]
        if tag.get("class"):
            keep["class"] = tag["class"][:2]
        if tag.name == "a" and tag.get("href"):
            keep["href"] = tag["href"][:80]
        tag.attrs = keep
    return str(clone)[:limit]


def _compact_readable_text(html_text: str, limit: int = 10_000) -> str:
    try:
        import trafilatura
        txt = trafilatura.extract(html_text, output_format="txt", include_tables=True, deduplicate=True)
        if txt and len(txt.strip()) >= 80:
            return txt.strip()[:limit]
    except Exception:
        pass
    pruned = _prune_soup_copy(html_text)
    root = pruned.find("main") or pruned.body or pruned
    return root.get_text("\n", strip=True)[:limit]


async def _run_ai_extractor_llm(compact_text: str, dom_outline: str, prompt: str) -> Optional[dict]:
    """Run server-side AI extraction (either selector spec or direct structured JSON array)."""
    if not ai_router.is_configured():
        return None
    messages = [
        {
            "role": "system",
            "content": (
                "You turn public webpage content into clean structured JSON datasets.\n"
                "Return ONLY valid JSON matching ONE of these two formats:\n"
                '1) If extracting repeated items directly works best: {"mode":"records","records":[{...},{...}]}\n'
                '2) If a CSS selector extracts many uniform rows cleanly: {"mode":"selector","item_selector":"...","fields":{"col":"css_sel"}}\n'
                "Keep keys snake_case, values flat (string/number/bool/null), no markdown fences."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Extraction goal: {prompt[:240]}\n\n"
                f"Page readable content:\n{compact_text[:6500]}\n\n"
                f"Trimmed DOM outline:\n{dom_outline[:4500]}"
            ),
        },
    ]
    try:
        raw = await ai_router.achat(messages, temperature=0.1, max_tokens=1600)
        stripped = raw.strip()
        if stripped.startswith("```"):
            lines = stripped.splitlines()
            stripped = "\n".join(lines[1:-1]).strip()
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            return {"mode": "records", "records": parsed}
    except Exception as exc:
        logger.warning("AI extractor inference fallback: %s", exc)
    return None


async def _infer_css_spec_via_ai(html_text: str, prompt: str) -> Optional[dict]:
    pruned = _prune_soup_copy(html_text[:120_000])
    outline = _compact_dom_outline(pruned)
    compact_text = _compact_readable_text(html_text[:120_000])

    result = None
    if ai_router.is_configured():
        result = await _run_ai_extractor_llm(compact_text, outline, prompt)
    elif settings.DESKTOP_MODE:
        from desktop_bridge import proxy_extractor_ai
        result = await proxy_extractor_ai(compact_text, outline, prompt)
    return result


def _extract_semantic_fallback(soup: BeautifulSoup, base_url: str = "") -> list[dict]:
    """Extract repeating articles/cards when structured extractors find none."""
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
                    "url": urljoin(base_url, link["href"]) if (base_url and link) else (link["href"] if link else None),
                    "summary": text[:350],
                }
            )
        return records

    seen = set()
    for a in soup.find_all("a", href=True):
        label = a.get_text(" ", strip=True)
        href = a["href"]
        if len(label) >= 6 and href not in seen and not href.startswith(("#", "javascript:")):
            seen.add(href)
            full_href = urljoin(base_url, href) if base_url else href
            records.append({"title": label[:180], "url": full_href[:500]})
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
        "--virtual-time-budget=6000",
        "--dump-dom",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=24, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Local dynamic page render timed out.")

    if proc.returncode != 0 or not proc.stdout.strip():
        raise HTTPException(status_code=422, detail="Could not render dynamic page locally.")
    return proc.stdout[: settings.EXTRACTOR_MAX_BYTES]


def _extract_structured_from_html(
    text: str,
    url: str,
    extract_mode: str,
) -> tuple[list[dict], str]:
    """Deterministic multi-stage extraction without AI (embedded JSON -> tables -> grids -> cards -> Trafilatura -> links)."""
    soup = BeautifulSoup(text, "html.parser")
    used_mode = extract_mode
    records: list[dict] = []

    if extract_mode in ("auto", "json", "desktop_dynamic"):
        records = _extract_embedded_json(soup)
        if records:
            used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "embedded_json"

    if not records and extract_mode in ("auto", "table", "desktop_dynamic"):
        records = _extract_html_tables(soup)
        if records:
            used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "table"

    if not records and extract_mode in ("auto", "table", "desktop_dynamic"):
        records = _extract_aria_grids(soup)
        if records:
            used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "table"

    if not records and extract_mode == "json_ld":
        records = _extract_json_ld(soup)
        if records:
            used_mode = "json_ld"

    if not records and extract_mode in ("auto", "desktop_dynamic"):
        # Use rich JSON-LD only when it has multiple records (avoid 1-row SEO WebSite stubs overriding real page data)
        jld = _extract_json_ld(soup)
        if len(jld) >= 2:
            records = jld
            used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "json_ld"

    if not records and extract_mode in ("auto", "desktop_dynamic"):
        pruned = _prune_soup_copy(text)
        records = _extract_repeating_cards(pruned, base_url=url)
        if records:
            used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "cards"

        if not records:
            records = _extract_dl_specs(pruned)
            if records:
                used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "specs"

        if not records:
            records = _extract_trafilatura_structured(text, url=url)
            if records:
                used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "article_json"

        if not records:
            records = _extract_main_sections(pruned)
            if records:
                used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "sections"

        if not records:
            jld = _extract_json_ld(soup)
            if jld:
                records = jld
                used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "json_ld"

    if not records and extract_mode in ("auto", "desktop_dynamic"):
        records = _extract_semantic_fallback(soup, base_url=url)
        if records:
            used_mode = "desktop_dynamic" if extract_mode == "desktop_dynamic" else "semantic_links"

    return records, used_mode


async def extract_from_url(
    url: str,
    extract_mode: str = "auto",
    prompt: Optional[str] = None,
    selector_spec: Optional[dict] = None,
) -> dict[str, Any]:
    """Safely fetch URL and extract structured records + inferred schema."""
    escalated_dynamic = False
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
            records = _extract_with_selector_spec(soup, resolved_spec, base_url=url)
            if records:
                used_mode = "css_ai"
        elif prompt and extract_mode in ("auto", "css_ai", "desktop_dynamic"):
            inferred = await _infer_css_spec_via_ai(text, prompt)
            if isinstance(inferred, dict):
                if inferred.get("mode") == "records" and isinstance(inferred.get("records"), list):
                    records = [_flatten_dict(r) for r in inferred["records"][:500] if isinstance(r, dict) and r]
                    if records:
                        used_mode = "css_ai"
                elif inferred.get("item_selector") and isinstance(inferred.get("fields"), dict):
                    records = _extract_with_selector_spec(soup, inferred, base_url=url)
                    if records:
                        used_mode = "css_ai"
                        resolved_spec = inferred

        if not records:
            records, used_mode = _extract_structured_from_html(text, url, extract_mode)

        # Desktop Auto-Escalation: if static Auto Detect only got thin link chrome / SPA shell, render locally with Edge RAM
        looks_like_spa_or_thin_links = (
            extract_mode == "auto"
            and settings.DESKTOP_MODE
            and used_mode in ("semantic_links", "auto")
            and len(records) < 40
            and ("<script" in text.lower() or len(records) < 5)
        )
        if looks_like_spa_or_thin_links:
            try:
                dyn_text = _render_dynamic_dom(url)
                dyn_lower = dyn_text[:8000].lower()
                if not any(marker in dyn_lower for marker in _CHALLENGE_MARKERS):
                    dyn_records, dyn_mode = _extract_structured_from_html(dyn_text, url, "auto")
                    if dyn_records and (dyn_mode != "semantic_links" or len(dyn_records) > len(records)):
                        records = dyn_records
                        used_mode = f"desktop_dynamic:{dyn_mode}"
                        escalated_dynamic = True
            except Exception as exc:
                logger.debug("Desktop auto dynamic escalation skipped (%s).", exc)

    cleaned = _clean_records(records)
    if not cleaned:
        raise HTTPException(
            status_code=422,
            detail="No structured tables, cards, articles, or feeds were detected on that public page.",
        )

    schema_info = _detect_schema(cleaned)
    return {
        "records": cleaned,
        "record_count": len(cleaned),
        "extract_mode": used_mode,
        "escalated_dynamic": escalated_dynamic,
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


class AiAssistRequest(BaseModel):
    compact_text: str = Field(..., min_length=20, max_length=12000)
    dom_outline: str = Field("", max_length=10000)
    prompt: str = Field(..., min_length=2, max_length=300)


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


@router.post("/ai-assist")
@limiter.limit(settings.RATE_LIMIT_EXTRACTOR)
async def extractor_ai_assist(
    request: Request,
    body: AiAssistRequest,
    current_user: User = Depends(get_current_user),
):
    """Cloud AI schema/record inference endpoint used by OmniCore Desktop (keeps LLM keys off client PCs)."""
    result = await _run_ai_extractor_llm(body.compact_text, body.dom_outline, body.prompt)
    if not result:
        raise HTTPException(status_code=503, detail="AI extractor is not configured on this server.")
    return success_response(data=result)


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
            "escalated_dynamic": extracted["escalated_dynamic"],
            "selector_spec": extracted["selector_spec"],
            "record_count": extracted["record_count"],
            "schema": extracted["schema"],
            "sample_records": extracted["records"][:100],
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
    if not existing:
        from billing import enforce_custom_api_limit
        enforce_custom_api_limit(db, current_user)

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
    from billing import check_and_increment_usage, enforce_page_size
    enforce_page_size(current_user, page_size)

    ds = db.query(CustomDataset).filter_by(user_id=current_user.id, slug=slug, is_active=True).first()
    if not ds:
        raise HTTPException(status_code=404, detail="Custom dataset not found.")
    check_and_increment_usage(db, current_user, "api_calls")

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


@router.get("/{slug}/export")
@limiter.limit(settings.RATE_LIMIT_API)
def export_my_dataset(
    request: Request,
    slug: str,
    format: str = Query("json", pattern="^(json|csv)$"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Download the full extracted snapshot as .json or .csv cleanly."""
    ds = db.query(CustomDataset).filter_by(user_id=current_user.id, slug=slug, is_active=True).first()
    if not ds:
        raise HTTPException(status_code=404, detail="Custom dataset not found.")
    local_path = storage_manager.download_dataset(
        f"custom_{current_user.id}",
        ds.slug,
        version="latest",
        expected_hash=ds.integrity_hash,
    )
    if not local_path:
        raise HTTPException(status_code=503, detail="Custom dataset unavailable from storage.")
    df = pd.read_parquet(local_path)
    if format == "csv":
        buf = io.StringIO()
        df.to_csv(buf, index=False, quoting=csv.QUOTE_MINIMAL)
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{ds.slug}.csv"'},
        )
    payload = df.to_json(orient="records", date_format="iso", indent=2)
    return Response(
        content=payload,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{ds.slug}.json"'},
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
