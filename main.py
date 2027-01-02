"""
OmniCore — FastAPI Application Entry Point
Registers all routers, applies middleware, CORS, security headers,
initialises the database, seeds datasets, and starts the sync scheduler.
"""
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from config import settings
from database import db_session, init_db
from models import Dataset
from rate_limit import limiter

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("omnicore")
_START_MONOTONIC = time.monotonic()


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown lifecycle manager."""
    logger.info("OmniCore v%s starting (%s)…", settings.APP_VERSION, settings.ENVIRONMENT)

    init_db()
    if settings.database_url.startswith("sqlite") and ":memory:" not in settings.database_url:
        logger.info("SQLite database initialised at: %s", settings.DATABASE_PATH)
        db_parent = os.path.dirname(settings.DATABASE_PATH)
        if db_parent:
            os.makedirs(db_parent, exist_ok=True)
    else:
        logger.info("Database connection initialised.")

    os.makedirs(settings.DATASET_STORAGE_PATH, exist_ok=True)

    # Initialize HF Repository
    from hf_storage import hf_storage
    try:
        hf_storage.initialize_repository()
    except Exception as e:
        logger.error("Failed to initialize HF repository: %s", e)

    # Seed dataset catalog & optional bootstrap admin emails
    from datasets import seed_datasets
    from models import User
    with db_session() as db:
        seed_datasets(db)
        if settings.ADMIN_EMAILS:
            admin_emails = [e.strip().lower() for e in settings.ADMIN_EMAILS.split(",") if e.strip()]
            if admin_emails:
                updated = (
                    db.query(User)
                    .filter(User.email.in_(admin_emails), User.role != "admin")
                    .update({User.role: "admin"}, synchronize_session=False)
                )
                if updated:
                    db.commit()
                    logger.info("Promoted %d configured ADMIN_EMAILS account(s) to admin.", updated)
    with db_session() as db:
        count = db.query(Dataset).filter_by(is_active=True).count()
    logger.info("Dataset registry ready: %d datasets.", count)

    if not settings.DISABLE_SCHEDULER:
        from sync import scheduler
        scheduler.start()
        logger.info("Sync scheduler started.")

    if settings.DESKTOP_MODE:
        from desktop_bridge import load_saved_byok_into_settings
        load_saved_byok_into_settings()

    logger.info("OmniCore is ready.")
    yield

    logger.info("OmniCore shutting down…")
    if not settings.DISABLE_SCHEDULER:
        from sync import scheduler
        scheduler.stop()
        logger.info("Sync scheduler stopped.")


# ── Application ───────────────────────────────────────────────────────────────

_hide_docs = settings.is_production and settings.DISABLE_DOCS_IN_PROD

app = FastAPI(
    title="OmniCore API",
    description="Developer Data Infrastructure Platform — The Core of Developer Data.",
    version=settings.APP_VERSION,
    docs_url=None if _hide_docs else "/docs",
    redoc_url=None if _hide_docs else "/redoc",
    openapi_url=None if _hide_docs else "/openapi.json",
    lifespan=lifespan,
)

# Rate limiting
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


# ── CORS Middleware ────────────────────────────────────────────────────────────

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
    expose_headers=["X-Request-ID", "X-Response-Time"],
    max_age=600,
)


# ── Body Size Limit & Security Headers Middleware ─────────────────────────────

@app.middleware("http")
async def security_and_limits_middleware(request: Request, call_next):
    # Enforce request body size limit before parsing
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > settings.MAX_BODY_SIZE_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={"success": False, "message": "Request payload too large."},
                )
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"success": False, "message": "Invalid Content-Length header."},
            )
    elif request.method in ("POST", "PUT", "PATCH"):
        body = await request.body()
        if len(body) > settings.MAX_BODY_SIZE_BYTES:
            return JSONResponse(
                status_code=413,
                content={"success": False, "message": "Request payload too large."},
            )

    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    start_time = time.perf_counter()
    response: Response = await call_next(request)
    elapsed_ms = int((time.perf_counter() - start_time) * 1000)

    # Security headers applied across all environments
    response.headers["X-Request-ID"] = request_id[:64]
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["X-Response-Time"] = f"{elapsed_ms}ms"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data: https:; "
        "script-src 'self' https://apis.google.com https://accounts.google.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "connect-src 'self' https://identitytoolkit.googleapis.com https://securetoken.googleapis.com https://www.googleapis.com; "
        "frame-src 'self' https://*.firebaseapp.com https://accounts.google.com; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'self';"
    )

    if request.url.path.startswith("/static/") and response.status_code == 200:
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
    elif "text/html" in response.headers.get("content-type", ""):
        response.headers.setdefault("Cache-Control", "no-cache")

    if settings.is_production:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    return response


app.add_middleware(GZipMiddleware, minimum_size=500)


# ── Global Exception Handler ───────────────────────────────────────────────────

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled exception on %s %s: %s", request.method, request.url.path, exc, exc_info=True)
    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "message": "An internal server error occurred.",
            "detail": "Please try again later.",
        },
    )


# ── Routers ───────────────────────────────────────────────────────────────────

from auth import router as auth_router
from datasets import router as datasets_router
from sync import router as sync_router
from ai import router as ai_router, console_router, dashboard_router
from admin import router as admin_router
from billing import router as billing_router
from desktop_bridge import is_cloud_connected, router as desktop_router
from url_extractor import router as extractor_router
from mcp_server import mcp_config_router, mcp_http_router

API_PREFIX = "/api/v1"

app.include_router(auth_router, prefix=API_PREFIX)
app.include_router(datasets_router, prefix=API_PREFIX)
app.include_router(sync_router, prefix=API_PREFIX)
app.include_router(ai_router, prefix=API_PREFIX)
app.include_router(console_router, prefix=API_PREFIX)
app.include_router(dashboard_router, prefix=API_PREFIX)
app.include_router(admin_router, prefix=API_PREFIX)
app.include_router(billing_router, prefix=API_PREFIX)
app.include_router(desktop_router, prefix=API_PREFIX)
app.include_router(extractor_router, prefix=API_PREFIX)
app.include_router(mcp_config_router, prefix=API_PREFIX)
app.include_router(mcp_http_router)


# ── Health & Info Endpoints ────────────────────────────────────────────────────

@app.get("/health", tags=["Health"])
def health():
    """Health check endpoint for load balancers."""
    try:
        with db_session() as db:
            dataset_count = db.query(Dataset).filter_by(is_active=True).count()
        db_healthy = True
    except Exception:
        dataset_count = 0
        db_healthy = False

    from storage import storage_manager
    return {
        "status": "healthy" if db_healthy else "degraded",
        "version": settings.APP_VERSION,
        "database": "connected" if db_healthy else "error",
        "datasets": dataset_count,
        "desktop_mode": settings.DESKTOP_MODE,
        "cloud_connected": is_cloud_connected() if settings.DESKTOP_MODE else False,
        "storage_configured": bool(storage_manager.ordered_providers()),
        "uptime_s": round(time.monotonic() - _START_MONOTONIC, 1),
    }


@app.get(f"{API_PREFIX}/stats", tags=["Health"])
def platform_stats():
    """Public platform statistics."""
    from connectors import CONNECTOR_MAP
    from datasets import SOLUTION_PACKS

    with db_session() as db:
        from sqlalchemy import func
        total_datasets = db.query(Dataset).filter_by(is_active=True).count()
        domain_counts = (
            db.query(Dataset.domain, func.count(Dataset.id))
            .filter_by(is_active=True)
            .group_by(Dataset.domain)
            .all()
        )
        total_records = db.query(func.sum(Dataset.record_count)).filter_by(is_active=True).scalar() or 0
        avg_quality = db.query(func.avg(Dataset.quality_score)).filter_by(is_active=True).scalar() or 0.0

    return {
        "success": True,
        "data": {
            "total_datasets": total_datasets,
            "total_records_indexed": int(total_records),
            "average_quality_score": round(float(avg_quality), 2),
            "domains": {row[0]: row[1] for row in domain_counts},
            "solution_packs": len(SOLUTION_PACKS),
            "connectors_supported": len(CONNECTOR_MAP),
            "api_version": "v1",
        },
    }


# ── Static Files (React Frontend) ─────────────────────────────────────────────

static_dir = os.path.join(os.path.dirname(__file__), "static")
STATIC_ROOT = Path(static_dir).resolve()

inner_static = os.path.join(static_dir, "static")
if os.path.exists(inner_static):
    app.mount("/static", StaticFiles(directory=inner_static), name="static")


@app.get("/{full_path:path}", tags=["Frontend"], include_in_schema=False)
async def serve_react_app(full_path: str):
    """Catch-all route to serve the React SPA and static files safely."""
    if full_path.startswith("api/"):
        return JSONResponse(status_code=404, content={"success": False, "message": "API endpoint not found."})

    # Explicitly reject traversal sequences, backslashes, or null bytes
    if ".." in full_path or "\\" in full_path or "\x00" in full_path:
        return JSONResponse(status_code=404, content={"success": False, "message": "Not found."})

    if full_path:
        rel_path = full_path.lstrip("/")
        if rel_path:
            candidate = (STATIC_ROOT / rel_path).resolve()
            if not candidate.is_relative_to(STATIC_ROOT):
                return JSONResponse(status_code=404, content={"success": False, "message": "Not found."})
            if candidate.is_file():
                return FileResponse(candidate)

    index_file = (STATIC_ROOT / "index.html").resolve()
    if index_file.is_file() and index_file.is_relative_to(STATIC_ROOT):
        return FileResponse(index_file)

    return JSONResponse(
        status_code=404,
        content={"error": "Frontend build not found. Please build React and place it in the static/ folder."},
    )


# ── Entry Point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", 8000)),
        reload=settings.DEBUG,
        log_level="debug" if settings.DEBUG else "info",
    )
