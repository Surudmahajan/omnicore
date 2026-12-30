"""
OmniCore — Standalone Dataset Sync CLI
Runs outside the web server (e.g. GitHub Actions cron or manual admin execution).
Supports full acquisition + 2-way storage mirroring, overdue-only runs, and --dry-run verification.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gc
import json
import logging
import sys
import time
from typing import List

from acquisition import run_acquisition
from connectors import get_connector
from database import db_session, init_db
from datasets import DATASET_CATALOG, seed_datasets
from models import Dataset
from storage import storage_manager
from sync import _compute_next_sync, _is_due
from utils import utcnow

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("omnicore.sync_cli")


def _run_migrations() -> None:
    """Apply Alembic migrations if configured, otherwise fallback to init_db()."""
    try:
        from alembic import command
        from alembic.config import Config
        from pathlib import Path

        ini_path = Path(__file__).resolve().parent / "alembic.ini"
        if ini_path.exists():
            cfg = Config(str(ini_path))
            command.upgrade(cfg, "head")
            logger.info("Alembic migrations applied cleanly.")
            return
    except Exception as exc:
        logger.warning("Alembic migration step skipped/failed (%s); using init_db().", exc)
    init_db()


def _dry_run_dataset(slug: str, connector_name: str) -> dict:
    start = time.perf_counter()
    connector = get_connector(connector_name, config={"dataset_slug": slug})
    if not connector:
        return {"slug": slug, "ok": False, "error": f"No connector registered for '{connector_name}'."}
    try:
        result = connector.sync()
    finally:
        connector.close()
        gc.collect()
    elapsed = round(time.perf_counter() - start, 2)
    return {
        "slug": slug,
        "ok": bool(result.success and result.record_count > 0),
        "records": result.record_count,
        "quality_score": result.quality_score,
        "elapsed_s": elapsed,
        "error": result.error,
    }


def _sync_live_dataset(slug: str) -> dict:
    start = time.perf_counter()
    try:
        ok = run_acquisition(slug)
    finally:
        gc.collect()
    elapsed = round(time.perf_counter() - start, 2)
    error_msg = None
    records = 0
    mirrors = {}
    with db_session() as db:
        ds = db.query(Dataset).filter_by(slug=slug).first()
        if ds:
            if ok:
                ds.next_sync = _compute_next_sync(ds.sync_frequency)
            records = ds.record_count or 0
            mirrors = ds.mirror_backends_dict
            if not ok:
                latest_err = sorted(ds.sync_logs, key=lambda s: s.started_at, reverse=True)
                error_msg = latest_err[0].error_message if latest_err else "Acquisition failed"
    return {
        "slug": slug,
        "ok": ok,
        "records": records,
        "mirrors": mirrors,
        "elapsed_s": elapsed,
        "error": error_msg,
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OmniCore Scheduled Dataset Sync Runner")
    parser.add_argument("--all", action="store_true", help="Sync all active datasets")
    parser.add_argument("--due", action="store_true", help="Sync only datasets overdue for sync")
    parser.add_argument("--slug", action="append", default=[], help="Specific dataset slug(s) to sync")
    parser.add_argument("--domain", action="append", default=[], help="Filter sync by dataset domain(s)")
    parser.add_argument("--dry-run", action="store_true", help="Validate upstream connectors without writing to cloud storage")
    parser.add_argument("--migrate", action="store_true", help="Run Alembic migrations and seed catalog before syncing")
    parser.add_argument("--workers", type=int, default=3, help="Max concurrent dataset sync workers")
    args = parser.parse_args(argv)

    if args.migrate or not args.dry_run:
        _run_migrations()
        with db_session() as db:
            seed_datasets(db)
        if not args.dry_run:
            storage_manager.initialize_repository()
            reg = storage_manager.get_registry() or []
            if len(reg) < len(DATASET_CATALOG):
                storage_manager.update_registry(DATASET_CATALOG)

    wanted_domains = {d.strip().lower() for d in args.domain if d.strip()}
    targets: List[tuple[str, str]] = []
    if args.dry_run and not args.migrate:
        catalog_map = {d["slug"]: d for d in DATASET_CATALOG}
        if args.slug:
            for s in args.slug:
                targets.append((s, (catalog_map.get(s) or {}).get("connector", "")))
        elif wanted_domains:
            targets = [(d["slug"], d["connector"]) for d in DATASET_CATALOG if d["domain"].lower() in wanted_domains]
        else:
            targets = [(d["slug"], d["connector"]) for d in DATASET_CATALOG]
    else:
        with db_session() as db:
            rows = db.query(Dataset).filter_by(is_active=True).all()
            if args.slug:
                wanted = set(args.slug)
                rows = [r for r in rows if r.slug in wanted]
            elif args.due:
                rows = [r for r in rows if _is_due(r)]
            elif not args.all:
                rows = [r for r in rows if _is_due(r)]
            if wanted_domains:
                rows = [r for r in rows if (r.domain or "").lower() in wanted_domains]
            targets = [(r.slug, r.connector) for r in rows]

    if not targets:
        logger.info("No datasets scheduled for sync.")
        return 0

    logger.info("Starting sync run for %d dataset(s) (dry_run=%s)...", len(targets), args.dry_run)
    results = []
    max_workers = max(1, min(args.workers, 6))

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        if args.dry_run:
            futures = {pool.submit(_dry_run_dataset, slug, conn): slug for slug, conn in targets}
        else:
            futures = {pool.submit(_sync_live_dataset, slug): slug for slug, _ in targets}

        for fut in as_completed(futures):
            slug = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {"slug": slug, "ok": False, "error": str(exc)}
            results.append(res)
            status_tag = "OK" if res["ok"] else "FAIL"
            logger.info("[%s] %s -> %s", status_tag, slug, json.dumps(res, default=str))

    failed = [r for r in results if not r["ok"]]
    logger.info(
        "Sync complete: %d succeeded, %d failed out of %d.",
        len(results) - len(failed),
        len(failed),
        len(results),
    )

    if failed:
        print("\nFAILED DATASETS:")
        for item in failed:
            print(f" - {item['slug']}: {item.get('error')}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
