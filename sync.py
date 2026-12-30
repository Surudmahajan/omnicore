"""
OmniCore — Sync Engine
Manages automatic dataset synchronisation.
"""
import gc
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from acquisition import run_acquisition
from auth import require_role
from config import settings
from database import db_session, get_db
from models import Dataset, SyncLog, User, _iso_utc
from utils import Timer, ensure_utc, success_response, utcnow

logger = logging.getLogger("omnicore.sync")

# Strictly 1 sync at a time inside the web server so memory never spikes past container limits
_SYNC_SEMAPHORE = threading.BoundedSemaphore(1)


# ── Sync Frequency Helpers ────────────────────────────────────────────────────

FREQUENCY_DELTA: dict[str, timedelta] = {
    "daily": timedelta(days=1),
    "weekly": timedelta(weeks=1),
    "monthly": timedelta(days=30),
    "yearly": timedelta(days=365),
    "quarterly": timedelta(days=90),
    "manual": timedelta(days=36500),
}


def _is_due(dataset: Dataset) -> bool:
    """Return True if the dataset's next_sync is overdue."""
    if dataset.sync_frequency == "manual":
        return False
    if dataset.next_sync is None:
        return True
    return utcnow() >= ensure_utc(dataset.next_sync)


def _compute_next_sync(frequency: str) -> datetime:
    delta = FREQUENCY_DELTA.get(frequency, timedelta(weeks=1))
    return utcnow() + delta


# ── Sync Worker ───────────────────────────────────────────────────────────────

def _sync_worker(dataset_slug: str) -> None:
    """Background thread target bounded by _SYNC_SEMAPHORE."""
    acquired = _SYNC_SEMAPHORE.acquire(timeout=300)
    if not acquired:
        logger.warning("Timed out waiting for sync slot for %s", dataset_slug)
        return
    try:
        logger.info("Starting sync for dataset: %s", dataset_slug)
        success = run_acquisition(dataset_slug)

        with db_session() as db:
            dataset = db.query(Dataset).filter_by(slug=dataset_slug).first()
            if dataset:
                if success:
                    dataset.next_sync = _compute_next_sync(dataset.sync_frequency)
                    logger.info("Sync succeeded for %s. Next sync: %s", dataset_slug, dataset.next_sync)
                else:
                    # Short retry backoff (1 hour) instead of advancing full period on failure
                    dataset.next_sync = utcnow() + timedelta(hours=1)
                    logger.warning("Sync failed for %s; scheduled retry in 1h.", dataset_slug)
    finally:
        _SYNC_SEMAPHORE.release()
        gc.collect()


def sync_dataset(slug: str) -> threading.Thread:
    """Trigger an asynchronous sync for a dataset."""
    thread = threading.Thread(target=_sync_worker, args=(slug,), daemon=True, name=f"sync-{slug}")
    thread.start()
    return thread


# ── Scheduled Sync Runner ─────────────────────────────────────────────────────

class SyncScheduler:
    """Background scheduler that wakes periodically and syncs overdue datasets."""

    def __init__(
        self,
        check_interval_seconds: Optional[int] = None,
        startup_delay_seconds: Optional[int] = None,
    ):
        interval = check_interval_seconds or max(300, settings.SYNC_INTERVAL_HOURS * 3600)
        self.check_interval = interval
        self.startup_delay = (
            settings.SYNC_STARTUP_DELAY_SECONDS
            if startup_delay_seconds is None
            else max(0, startup_delay_seconds)
        )
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name="sync-scheduler",
        )
        self._thread.start()
        logger.info("Sync scheduler started (interval: %ds).", self.check_interval)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("Sync scheduler stopped.")

    def _run(self) -> None:
        if self.startup_delay > 0:
            self._stop_event.wait(timeout=self.startup_delay)
        while not self._stop_event.is_set():
            self._check_and_sync()
            self._stop_event.wait(timeout=self.check_interval)

    def _check_and_sync(self) -> None:
        try:
            with db_session() as db:
                due_datasets = (
                    db.query(Dataset)
                    .filter_by(is_active=True)
                    .filter(Dataset.sync_frequency != "manual")
                    .all()
                )
                to_sync = [ds.slug for ds in due_datasets if _is_due(ds)]

            if not to_sync:
                logger.debug("No datasets due for sync.")
                return

            cap = max(1, settings.SYNC_MAX_PER_CYCLE)
            batch = to_sync[:cap]
            logger.info(
                "Syncing %d of %d overdue dataset(s) sequentially: %s",
                len(batch),
                len(to_sync),
                batch,
            )
            for slug in batch:
                if self._stop_event.is_set():
                    break
                _sync_worker(slug)
                time.sleep(2)

        except Exception as exc:
            logger.error("Sync scheduler error: %s", exc)


scheduler = SyncScheduler(check_interval_seconds=3600)


# ── Router ────────────────────────────────────────────────────────────────────

router = APIRouter(prefix="/sync", tags=["Sync"])


@router.post("/{slug}")
def trigger_sync(
    slug: str,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Manually trigger a sync for a specific dataset (Admin only)."""
    dataset = db.query(Dataset).filter_by(slug=slug, is_active=True).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found.")

    running = db.query(SyncLog).filter_by(dataset_id=dataset.id, status="running").first()
    if running:
        started = ensure_utc(running.started_at)
        if started and (utcnow() - started) < timedelta(minutes=30):
            return success_response(message="Sync already in progress for this dataset.")
        running.status = "failed"
        running.error_message = "Marked stale after exceeding 30m timeout."
        running.completed_at = utcnow()
        db.commit()

    sync_dataset(slug)

    return success_response(
        message=f"Sync started for '{dataset.name}'. Check /sync/{slug}/status for progress.",
    )


@router.get("/{slug}/status")
def get_sync_status(
    slug: str,
    db: Session = Depends(get_db),
):
    """Get sanitized sync status for a dataset."""
    with Timer() as t:
        dataset = db.query(Dataset).filter_by(slug=slug, is_active=True).first()
        if not dataset:
            raise HTTPException(status_code=404, detail="Dataset not found.")

        latest_log = (
            db.query(SyncLog)
            .filter_by(dataset_id=dataset.id)
            .order_by(SyncLog.started_at.desc())
            .first()
        )

    return success_response(
        data={
            "dataset_slug": slug,
            "dataset_name": dataset.name,
            "last_sync": _iso_utc(dataset.last_sync),
            "next_sync": _iso_utc(dataset.next_sync),
            "sync_frequency": dataset.sync_frequency,
            "processing_status": dataset.processing_status,
            "latest_log": {
                "status": latest_log.status,
                "started_at": _iso_utc(latest_log.started_at),
                "completed_at": _iso_utc(latest_log.completed_at),
                "records_before": latest_log.records_before,
                "records_after": latest_log.records_after,
            } if latest_log else None,
        },
        execution_time_ms=t.elapsed_ms,
    )


@router.get("/")
def list_sync_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Return recent sync history across all datasets (Admin only)."""
    with Timer() as t:
        from utils import paginate
        offset, limit = paginate(page, page_size)
        total = db.query(SyncLog).count()
        logs = (
            db.query(SyncLog)
            .order_by(SyncLog.started_at.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )

    return success_response(
        data=[
            {
                "id": log.id,
                "dataset_id": log.dataset_id,
                "status": log.status,
                "started_at": _iso_utc(log.started_at),
                "completed_at": _iso_utc(log.completed_at),
                "records_before": log.records_before,
                "records_after": log.records_after,
                "error": log.error_message,
            }
            for log in logs
        ],
        count=len(logs),
        total=total,
        page=page,
        execution_time_ms=t.elapsed_ms,
    )
