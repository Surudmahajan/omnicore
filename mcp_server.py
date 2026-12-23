"""
OmniCore — Model Context Protocol (MCP) Server
Supports BOTH:
  1) Remote HTTP JSON-RPC endpoint (`POST /mcp` on FastAPI, Bearer omni_ API key auth)
  2) Local stdio server (`python mcp_server.py`) for Claude Desktop, Antigravity, & Cursor

Exposes OmniCore's 39 curated datasets, BuildPilot v2 architect, and tenant-isolated
URL-to-API endpoints directly to AI coding agents.
"""
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
import pyarrow.parquet as pq
from sqlalchemy.orm import Session

from ai import run_buildpilot, search_datasets
from auth import get_current_session_user, get_current_user, require_scope
from config import settings
from database import db_session, get_db
from datasets import SOLUTION_PACKS
from models import APIKey, CustomDataset, Dataset, UsageStat, User
from rate_limit import limiter
from storage import storage_manager
from utils import paginate, success_response, utcnow

logger = logging.getLogger("omnicore.mcp")

MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS = [
    {
        "name": "omnicore_search_datasets",
        "description": "Search OmniCore's 39+ curated real-source datasets by keyword or domain.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search terms (e.g. 'hospitals', 'pypi', 'earthquakes')"},
                "domain": {"type": "string", "description": "Optional domain filter"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 25, "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "omnicore_get_dataset",
        "description": "Inspect full schema, statistics, provenance, and endpoint URL for an OmniCore dataset slug.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Dataset slug (e.g. 'usgs-global-earthquakes')"},
            },
            "required": ["slug"],
        },
    },
    {
        "name": "omnicore_query_dataset",
        "description": "Fetch paginated real records from an OmniCore curated Parquet dataset.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Dataset slug"},
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["slug"],
        },
    },
    {
        "name": "omnicore_list_solution_packs",
        "description": "List all OmniCore curated multi-dataset Solution Packs.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "omnicore_buildpilot_recommend",
        "description": "Run BuildPilot v2 to recommend an OmniCore dataset stack & code examples for an app idea.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "idea": {"type": "string", "description": "Description of the project you want to build"},
            },
            "required": ["idea"],
        },
    },
    {
        "name": "omnicore_list_my_datasets",
        "description": "List custom URL-to-API endpoints published by the authenticated user.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "omnicore_query_my_dataset",
        "description": "Query paginated records from one of the authenticated user's custom URL-to-API endpoints.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Custom dataset slug"},
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["slug"],
        },
    },
]


def _read_parquet_page(category: str, slug: str, version: str, expected_hash: Optional[str], page: int, page_size: int) -> dict:
    local_path = storage_manager.download_dataset(category, slug, version=version, expected_hash=expected_hash)
    if not local_path:
        raise ValueError(f"Dataset '{slug}' Parquet artifact is unavailable in storage.")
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
    return {"total": total, "page": page, "count": len(rows_collected), "records": rows_collected}


async def _execute_tool(name: str, args: dict, user: Optional[User], db: Session) -> dict:
    if name == "omnicore_search_datasets":
        query = str(args.get("query") or "")
        domain = args.get("domain")
        limit = max(1, min(int(args.get("limit") or 8), 25))
        results = search_datasets(query, db, limit=limit, domain_filter=domain)
        return {"datasets": [d.to_dict(include_provenance=False) for d in results]}

    if name == "omnicore_get_dataset":
        slug = str(args.get("slug") or "")
        ds = db.query(Dataset).filter_by(slug=slug, is_active=True).first()
        if not ds:
            raise ValueError(f"Dataset '{slug}' not found.")
        return ds.to_dict(include_provenance=True)

    if name == "omnicore_query_dataset":
        slug = str(args.get("slug") or "")
        page = max(1, int(args.get("page") or 1))
        page_size = max(1, min(int(args.get("page_size") or 10), 50))
        ds = db.query(Dataset).filter_by(slug=slug, is_active=True).first()
        if not ds:
            raise ValueError(f"Dataset '{slug}' not found.")
        if user:
            from billing import check_and_increment_usage
            check_and_increment_usage(db, user, "api_calls")
        res = _read_parquet_page(ds.category, ds.slug, ds.version, ds.integrity_hash, page, page_size)
        if user:
            db.add(UsageStat(user_id=user.id, endpoint=f"mcp:omnicore_query_dataset/{slug}", dataset_id=ds.id, status_code=200))
            db.commit()
        return res

    if name == "omnicore_list_solution_packs":
        return {"solution_packs": SOLUTION_PACKS}

    if name == "omnicore_buildpilot_recommend":
        idea = str(args.get("idea") or "").strip()
        if len(idea) < 5:
            raise ValueError("Provide a project idea with at least 5 characters.")
        if user:
            from billing import check_and_increment_usage
            check_and_increment_usage(db, user, "buildpilot_calls")
        return await run_buildpilot(idea, db)

    if name == "omnicore_list_my_datasets":
        if not user:
            raise ValueError("Authentication required for custom datasets.")
        rows = db.query(CustomDataset).filter_by(user_id=user.id, is_active=True).all()
        return {"custom_datasets": [r.to_dict() for r in rows]}

    if name == "omnicore_query_my_dataset":
        if not user:
            raise ValueError("Authentication required for custom datasets.")
        slug = str(args.get("slug") or "")
        page = max(1, int(args.get("page") or 1))
        page_size = max(1, min(int(args.get("page_size") or 10), 50))
        ds = db.query(CustomDataset).filter_by(user_id=user.id, slug=slug, is_active=True).first()
        if not ds:
            raise ValueError(f"Custom dataset '{slug}' not found.")
        from billing import check_and_increment_usage
        check_and_increment_usage(db, user, "api_calls")
        return _read_parquet_page(f"custom_{user.id}", ds.slug, "latest", ds.integrity_hash, page, page_size)

    raise KeyError(f"Unknown tool: {name}")


async def handle_mcp_jsonrpc(payload: dict[str, Any], user: Optional[User], db: Session) -> Optional[dict[str, Any]]:
    """Process a single MCP JSON-RPC 2.0 request and return a JSON-RPC response dict (or None for notifications)."""
    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    def _ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "notifications/initialized":
        return None if req_id is None else _ok({})

    if method == "initialize":
        return _ok(
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
                "serverInfo": {"name": "omnicore-mcp", "version": settings.APP_VERSION},
            }
        )

    if method == "ping":
        return _ok({})

    if method == "tools/list":
        return _ok({"tools": MCP_TOOLS})

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        try:
            data = await _execute_tool(tool_name, arguments, user, db)
            return _ok(
                {
                    "content": [{"type": "text", "text": json.dumps(data, indent=2, default=str)}],
                    "isError": False,
                }
            )
        except KeyError as exc:
            return _err(-32601, str(exc))
        except Exception as exc:
            return _ok(
                {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                }
            )

    if method == "resources/list":
        rows = db.query(Dataset).filter_by(is_active=True).order_by(Dataset.popularity.desc()).limit(50).all()
        return _ok(
            {
                "resources": [
                    {
                        "uri": f"omnicore://datasets/{d.slug}",
                        "name": d.name,
                        "description": d.description[:160],
                        "mimeType": "application/json",
                    }
                    for d in rows
                ]
            }
        )

    if method == "resources/read":
        uri = str(params.get("uri") or "")
        if not uri.startswith("omnicore://datasets/"):
            return _err(-32602, "Invalid resource URI.")
        slug = uri.removeprefix("omnicore://datasets/").strip("/")
        ds = db.query(Dataset).filter_by(slug=slug, is_active=True).first()
        if not ds:
            return _err(-32004, f"Dataset '{slug}' not found.")
        return _ok(
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(ds.to_dict(include_provenance=True), indent=2, default=str),
                    }
                ]
            }
        )

    return _err(-32601, f"Method not found: {method}")


# ── FastAPI Routers (/mcp + /api/v1/mcp/config) ───────────────────────────────

mcp_http_router = APIRouter(tags=["MCP"])
mcp_config_router = APIRouter(prefix="/mcp", tags=["MCP"])


@mcp_http_router.post("/mcp")
@limiter.limit(settings.RATE_LIMIT_MCP)
async def mcp_http_endpoint(
    request: Request,
    current_user: User = Depends(require_scope("mcp:access")),
    db: Session = Depends(get_db),
):
    """Remote Streamable/HTTP JSON-RPC 2.0 MCP endpoint authenticated via Bearer omni_ key or JWT."""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON-RPC payload.")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON-RPC payload must be an object.")

    res = await handle_mcp_jsonrpc(payload, current_user, db)
    if res is None:
        return {"jsonrpc": "2.0", "ok": True}
    return res


@mcp_config_router.get("/config")
def get_mcp_client_configs(current_user: User = Depends(get_current_session_user)):
    """Return ready-to-paste MCP client configurations for Claude Desktop & Antigravity."""
    base_url = settings.PUBLIC_BASE_URL.rstrip("/")
    backend_dir = str(Path(__file__).resolve().parent).replace("\\", "/")
    return success_response(
        data={
            "remote_http": {
                "mcpServers": {
                    "omnicore": {
                        "url": f"{base_url}/mcp",
                        "headers": {
                            "Authorization": "Bearer YOUR_OMNICORE_API_KEY"
                        },
                    }
                }
            },
            "local_stdio": {
                "mcpServers": {
                    "omnicore-local": {
                        "command": "python",
                        "args": [f"{backend_dir}/mcp_server.py"],
                        "env": {
                            "OMNICORE_API_KEY": "YOUR_OMNICORE_API_KEY"
                        },
                    }
                }
            },
            "tools": [t["name"] for t in MCP_TOOLS],
        }
    )


# ── Local Stdio Entrypoint ────────────────────────────────────────────────────

def _resolve_stdio_user(db: Session) -> Optional[User]:
    raw_key = os.environ.get("OMNICORE_API_KEY", "").strip()
    if not raw_key:
        return None
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    key_rec = db.query(APIKey).filter_by(key_hash=key_hash, is_active=True).first()
    if not key_rec:
        return None
    return db.query(User).filter_by(id=key_rec.user_id, is_active=True).first()


async def _stdio_loop() -> None:
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        raw = line.strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except Exception as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        with db_session() as db:
            user = _resolve_stdio_user(db)
            resp = await handle_mcp_jsonrpc(payload, user, db)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    asyncio.run(_stdio_loop())
