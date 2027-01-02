<img width="4320" height="1440" alt="OmniCore Banner" src="https://github.com/user-attachments/assets/c698b2cd-da84-4cb0-9276-125c6a7244aa" />

# OmniCore — Developer Data Infrastructure & URL-to-API Platform

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Neon%20%2B%20SQLite-4169E1?logo=postgresql&logoColor=white)](https://neon.tech/)
[![License](https://img.shields.io/badge/License-Source--Available%20(All%20Rights%20Reserved)-C6AA75)](LICENSE)

> **One unified API infrastructure for 100+ continuously synced public datasets, AI-guided stack discovery, and legal URL-to-API extraction — across Cloud Web and Native Windows Desktop.**

**Live Web App:** https://omnicoreapi.onrender.com  
**Central Account & Downloads (Univo):** https://univosystems.vercel.app  
**Windows Installer (`v1.0.0`):** [Download `OmniCoreSetup.exe`](https://github.com/Surudmahajan/omnicore/releases/latest)  
**Original Demo Video:** https://www.youtube.com/watch?v=CcX74pM7mKk

---

## What OmniCore Solves

Developers, data engineers, and AI builders spend days finding reliable open data, cleaning inconsistent schemas, setting up storage, and hosting endpoints before writing application code. OmniCore eliminates that boilerplate:

- **100+ Curated & Normalized Datasets:** Healthcare, economics, electronics, AI/ML benchmarks, security advisories (`OSV`, `CISA KEV`, `EPSS`), geospatial, weather, and sports—automatically cleaned, schema-typed, versioned as Parquet, and served through one consistent REST API.
- **URL-to-API Structured Extractor:** Turn public product catalogs, release tables, JSON/RSS feeds, `__NEXT_DATA__` pages, and articles into clean JSON/CSV datasets and tenant-isolated Parquet REST APIs (`/api/v1/my-datasets/{slug}/data`).
- **BuildPilot AI Architect:** Describe your app in natural language to receive dataset recommendations, system architecture notes, and starter Python/JS integration code.
- **Hybrid Cloud + Native Desktop (`OmniCoreSetup.exe`):** Run local SQLite + Parquet caching and **Desktop-Only Dynamic JS Extraction** using your own PC's browser & RAM while staying synced to your Univo account—with **zero server API keys shipped in the installer**.

---

## Architecture

```text
┌───────────────────────── UNIVO CENTRAL SSO ─────────────────────────┐
│  Firebase Identity (Google / Email) · Plan Quotas · API Key Hub     │
└──────────────────┬─────────────────────────────┬────────────────────┘
                   │ Web Redirect (#univo_sso)   │ Loopback Browser Flow (127.0.0.1)
                   ▼                             ▼
┌──────────────────────────── OMNICORE APP ───────────────────────────┐
│  FastAPI Backend + Embedded React Glassmorphism SPA (static/)       │
│  ├─ Data Explorer & API Console  (/api/v1/datasets/*)               │
│  ├─ URL-to-API Extractor         (/api/v1/my-datasets/*)            │
│  │    ├─ Static SSRF + robots.txt Safe Fetcher (httpx)              │
│  │    ├─ Embedded JSON / Tables / ARIA Grids / Card-Grid Snapper    │
│  │    ├─ Trafilatura Structured Content + Cloud AI Proxy (/ai-assist)│
│  │    └─ Desktop-Only Edge/Chrome --dump-dom JS Escalation          │
│  ├─ BuildPilot AI Router         (OpenRouter + NVIDIA NIM failover) │
│  ├─ MCP Server                   (/mcp)                             │
│  └─ Admin Control Plane          (/api/v1/admin/*)                  │
└──────────┬──────────────────────────────────┬───────────────────────┘
           │                                  │
           ▼                                  ▼
  Neon PostgreSQL (Cloud) /          2-Way Parquet Storage Mirror
  SQLite Desktop Cache               (HuggingFace Hub + S3 / B2)
```

---

## How to Use OmniCore

### Option A: Cloud Web App
1. Open **https://omnicoreapi.onrender.com**.
2. Click **Continue with Univo Account →** to sign in with Google or Email via Univo SSO (no separate password needed).
3. **Explore Datasets:** Browse **Data Explorer**, inspect detected column types and quality scores, or open **BuildPilot** to generate a tailored dataset stack for your project.
4. **Create an API Key:** Mint an `omni_...` key in **API Console** (or manage all keys from your **Univo Dashboard**).
5. **Query Data via REST:**
   ```bash
   curl -H "Authorization: Bearer omni_YOUR_KEY" \
     "https://omnicoreapi.onrender.com/api/v1/datasets/arduino-libraries/data?page=1&page_size=20"
   ```

### Option B: Windows Desktop App (`OmniCoreSetup.exe`)
1. Download **`OmniCoreSetup.exe`** from [GitHub Releases](https://github.com/Surudmahajan/omnicore/releases/latest) or `univosystems.vercel.app`.
2. Install and launch **OmniCore Desktop**.
3. Click **Continue with Univo Account →**. Your default system browser (`Chrome`, `Brave`, or `Edge`) opens Univo so you can reuse your existing Google session cleanly and return straight to your Desktop dashboard.
4. **Use Desktop-Only Dynamic JS Extraction:** In **URL-to-API**, `Auto Detect` automatically escalates JavaScript/SPA pages to your local headless Edge/Chrome (using your own PC RAM), or you can select **`Dynamic JS Page (Desktop Active)`** directly.

### Using URL-to-API Extractor
1. Open **URL-to-API** (`/extractor`) and paste any public `http://` / `https://` URL (for example a storefront catalog, release table, docs page, RSS feed, or JSON endpoint).
2. Pick an extraction mode (`Auto Detect`, `HTML Table`, `JSON Feed`, `RSS / Atom`, `JSON-LD`, `AI Selector`, or `Dynamic JS Page`) and optionally add a short hint such as `"extract product titles, prices, and links"`.
3. Click **Preview Data & Schema** to inspect up to 100 extracted records and download `.json` or `.csv` immediately.
4. Enter an **API Name** and click **Publish Private API** to store a versioned Parquet snapshot at:
   - `GET /api/v1/my-datasets/{slug}/data`
   - `GET /api/v1/my-datasets/{slug}/export?format=json|csv`

---

## Security & Legal Guardrails

- **Strict SSRF Prevention:** Rejects non-HTTP(S) schemes, credentials in URLs, non-standard ports, private/loopback/link-local/metadata IP resolutions, and validates every redirect hop.
- **Compliance by Default:** Checks `robots.txt` (`OmniCoreBot/2.0`), refuses HTTP `401`/`403`/rate-limit/Cloudflare/CAPTCHA gates, and never circumvents paywalls or anti-bot checks.
- **Server-Side Auth & Secret Hygiene:** Verifies Firebase ID tokens server-side (`firebase-admin` revocation checks + Google JWKS verification), uses `Argon2id` + `PyJWT` + `HttpOnly` cookies, and strips all developer `.env`/DB/key files from desktop builds (`DESKTOP_MODE` generates a per-machine `JWT_SECRET`).

---

## Local Development Setup

### Requirements
- **Python 3.11+** (`3.13` tested)
- Optional: PostgreSQL (`DATABASE_URL`), HuggingFace / S3 storage credentials, OpenRouter / NVIDIA NIM keys, and Firebase project config (runs cleanly out-of-the-box on local SQLite when cloud vars are unset).

### Run the Server Locally
```bash
git clone https://github.com/Surudmahajan/omnicore.git
cd omnicore

python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env    # Set JWT_SECRET (32+ chars) and optional keys

uvicorn main:app --reload
```

Open **http://localhost:8000** (or **http://localhost:8000/health**).

### Run the Automated Test Suite
```bash
pytest -q
```
Includes contract tests, security/SSRF/auth RBAC tests, storage/Alembic migration tests, desktop bridge tests, and URL-to-API extractor tests (**77 tests**).

### Package the Windows Desktop App & Installer
```powershell
pip install -r requirements-desktop.txt
powershell -ExecutionPolicy Bypass -File .\desktop\build_installer.ps1
```
Produces the standalone PyInstaller bundle in `dist\OmniCore\` and the Inno Setup 6 installer at `dist\OmniCoreSetup.exe`.

---

## Repository Structure

```text
main.py                    FastAPI app entrypoint, middleware, CORS, security headers
config.py / models.py      Pydantic settings & SQLAlchemy/Alembic models
auth.py / firebase_auth.py PyJWT + Argon2id + Univo Firebase server verification & RBAC
datasets.py / catalog      100+ dataset catalog, connectors, and versioned Parquet sync
url_extractor.py           Multi-stage URL-to-API extractor (Trafilatura, cards, JSON, Edge JS)
ai.py / ai_router.py       BuildPilot architect + OpenRouter/NVIDIA multi-key router
billing.py / admin.py      Quotas, plan limits, audit logs, and Admin control endpoints
desktop_app.py             Windows native desktop entrypoint (pywebview + local runtime)
desktop_bridge.py          Cloud-PC auth loopback bridge, BYOK, and BuildPilot/AI delegation
mcp_server.py              Model Context Protocol endpoint (/mcp)
desktop/                   PyInstaller spec, icon generator, Inno Setup installer script
static/ & static_bridge/   Built SPA frontend + Univo Firebase SSO & extractor export bridge
tests/                     Full pytest suite (77 tests)
```

---

## Team (`CodeCatalyst`)

- **Surud Mahajan**
- **Shravani**
- **Shankilya**
- **Snehal**

---

## License

Copyright (c) 2026-2027 Surud Mahajan (Team CodeCatalyst / Univo Ecosystem).  
Licensed under the **Proprietary Source-Available Evaluation & Portfolio License** — see [`LICENSE`](LICENSE) for full terms. Viewing, cloning, and running locally for technical evaluation or portfolio review is permitted; commercial use or hosted re-deployment without written permission is prohibited.
