"""
OmniCore — Admin Panel API (/api/v1/admin/*)
Strictly RBAC-protected (JWT session with role == 'admin').
Provides user & subscription-tier management, DB-enforced single test-user slot,
AI router telemetry, storage failover diagnostics, sync operations, and audit logs.
"""
from datetime import timedelta
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ai_router import ai_router
from auth import record_audit_event, require_role
from config import settings
from database import get_db
from models import (
    APIKey,
    AuditEvent,
    CustomDataset,
    Dataset,
    SyncLog,
    UsageStat,
    User,
    _iso_utc,
)
from rate_limit import get_client_ip
from storage import storage_manager
from sync import sync_dataset
from utils import Timer, paginate, success_response, utcnow

logger = logging.getLogger("omnicore.admin")

router = APIRouter(prefix="/admin", tags=["Admin"])


def _serialize_user_admin(u: User, db: Session) -> dict:
    active_keys = db.query(APIKey).filter_by(user_id=u.id, is_active=True).count()
    custom_apis = db.query(CustomDataset).filter_by(user_id=u.id, is_active=True).count()
    return {
        "id": u.id,
        "email": u.email,
        "username": u.username,
        "role": u.role,
        "plan_tier": u.plan_tier,
        "is_test_user": bool(u.is_test_user),
        "is_subscription_exempt": u.is_subscription_exempt,
        "is_active": bool(u.is_active),
        "failed_login_count": u.failed_login_count,
        "locked_until": _iso_utc(u.locked_until),
        "active_api_keys": active_keys,
        "custom_datasets_count": custom_apis,
        "created_at": _iso_utc(u.created_at),
        "last_login": _iso_utc(u.last_login),
    }


@router.get("/overview")
def admin_overview(
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """System-wide telemetry overview for administrators."""
    with Timer() as t:
        total_users = db.query(User).count()
        active_users = db.query(User).filter_by(is_active=True).count()
        admin_count = db.query(User).filter_by(role="admin").count()
        test_user = db.query(User).filter_by(is_test_user=True).first()
        total_datasets = db.query(Dataset).filter_by(is_active=True).count()
        total_custom_apis = db.query(CustomDataset).filter_by(is_active=True).count()
        total_api_keys = db.query(APIKey).filter_by(is_active=True).count()
        since_24h = utcnow() - timedelta(hours=24)
        api_calls_24h = db.query(UsageStat).filter(UsageStat.created_at >= since_24h).count()
        api_calls_total = db.query(UsageStat).count()

        recent_syncs = db.query(SyncLog).order_by(SyncLog.started_at.desc()).limit(10).all()
        sync_failures_24h = (
            db.query(SyncLog)
            .filter(SyncLog.started_at >= since_24h, SyncLog.status == "failed")
            .count()
        )
        providers_active = [p.name for p in storage_manager.ordered_providers()]

    return success_response(
        data={
            "users": {
                "total": total_users,
                "active": active_users,
                "admins": admin_count,
                "test_user": (
                    {"id": test_user.id, "email": test_user.email, "username": test_user.username}
                    if test_user
                    else None
                ),
            },
            "datasets": {
                "total_curated": total_datasets,
                "total_custom_apis": total_custom_apis,
                "sync_failures_24h": sync_failures_24h,
            },
            "api_usage": {
                "active_api_keys": total_api_keys,
                "calls_24h": api_calls_24h,
                "calls_total": api_calls_total,
            },
            "storage": {
                "primary": settings.STORAGE_PRIMARY,
                "secondary": settings.STORAGE_SECONDARY,
                "active_providers": providers_active,
            },
            "ai_router": ai_router.status(),
            "recent_sync_statuses": [
                {
                    "id": s.id,
                    "dataset_id": s.dataset_id,
                    "status": s.status,
                    "records_after": s.records_after,
                    "started_at": _iso_utc(s.started_at),
                }
                for s in recent_syncs
            ],
        },
        execution_time_ms=t.elapsed_ms,
    )


@router.get("/users")
def admin_list_users(
    search: Optional[str] = Query(None, max_length=120),
    role: Optional[str] = Query(None, pattern="^(user|admin)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """List platform users with search & role filters."""
    with Timer() as t:
        q = db.query(User)
        if search:
            term = f"%{search.strip().lower()}%"
            q = q.filter(User.email.ilike(term) | User.username.ilike(term))
        if role:
            q = q.filter(User.role == role)
        total = q.count()
        offset, limit = paginate(page, page_size)
        users = q.order_by(User.created_at.desc()).offset(offset).limit(limit).all()

    return success_response(
        data=[_serialize_user_admin(u, db) for u in users],
        count=len(users),
        total=total,
        page=page,
        execution_time_ms=t.elapsed_ms,
    )


class AdminUpdateUserRequest(BaseModel):
    role: Optional[str] = Field(None, pattern="^(user|admin)$")
    plan_tier: Optional[str] = Field(None, pattern="^(free|pro|max|enterprise|exempt)$")
    is_active: Optional[bool] = None
    is_test_user: Optional[bool] = None
    force_reassign_test_user: bool = False
    unlock_account: bool = False


@router.patch("/users/{user_id}")
def admin_update_user(
    user_id: str,
    request: Request,
    body: AdminUpdateUserRequest,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Update a user's role, plan tier, lock status, active flag, or single test-user slot."""
    target = db.query(User).filter_by(id=user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    changes: dict = {}

    if body.role is not None and body.role != target.role:
        if target.id == current_user.id and body.role != "admin":
            admin_count = db.query(User).filter_by(role="admin", is_active=True).count()
            if admin_count <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot demote the sole active administrator.",
                )
        target.role = body.role
        changes["role"] = body.role

    if body.plan_tier is not None:
        normalized_tier = "enterprise" if body.plan_tier == "max" else body.plan_tier
        if normalized_tier != target.plan_tier:
            target.plan_tier = normalized_tier
            changes["plan_tier"] = normalized_tier

    if body.is_active is not None and body.is_active != target.is_active:
        if target.id == current_user.id and not body.is_active:
            raise HTTPException(status_code=400, detail="Cannot deactivate your own admin account.")
        target.is_active = body.is_active
        changes["is_active"] = body.is_active

    if body.unlock_account:
        target.failed_login_count = 0
        target.locked_until = None
        changes["unlocked"] = True

    if body.is_test_user is not None and body.is_test_user != target.is_test_user:
        if body.is_test_user:
            existing_holder = (
                db.query(User)
                .filter(User.is_test_user.is_(True), User.id != target.id)
                .first()
            )
            if existing_holder:
                if not body.force_reassign_test_user:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=(
                            f"Subscription-exempt test user slot is already assigned to "
                            f"'{existing_holder.email}'. Revoke it first or pass force_reassign_test_user=true."
                        ),
                    )
                existing_holder.is_test_user = False
                db.flush()
                changes["reassigned_from"] = existing_holder.email
            target.is_test_user = True
            target.plan_tier = "exempt"
        else:
            target.is_test_user = False
            if target.plan_tier == "exempt":
                target.plan_tier = "free"
        changes["is_test_user"] = body.is_test_user

    record_audit_event(
        db,
        action="admin.user_updated",
        actor_id=current_user.id,
        actor_ip=get_client_ip(request),
        target_type="user",
        target_id=target.id,
        detail=json.dumps(changes),
    )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only one subscription-exempt test user is permitted at a time.",
        )

    db.refresh(target)
    return success_response(
        data=_serialize_user_admin(target, db),
        message="User updated.",
    )


@router.get("/datasets")
def admin_list_datasets(
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """List curated datasets with sync & 2-way storage mirror status."""
    datasets = db.query(Dataset).order_by(Dataset.domain, Dataset.name).all()
    return success_response(
        data=[
            {
                "id": ds.id,
                "slug": ds.slug,
                "name": ds.name,
                "domain": ds.domain,
                "connector": ds.connector,
                "version": ds.version,
                "record_count": ds.record_count,
                "processing_status": ds.processing_status,
                "last_sync": _iso_utc(ds.last_sync),
                "next_sync": _iso_utc(ds.next_sync),
                "integrity_hash": ds.integrity_hash,
                "mirror_backends": ds.mirror_backends_dict,
                "mirror_synced_at": _iso_utc(ds.mirror_synced_at),
            }
            for ds in datasets
        ],
        count=len(datasets),
    )


@router.post("/datasets/{slug}/sync")
def admin_trigger_dataset_sync(
    slug: str,
    request: Request,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Admin-panel shortcut to trigger an immediate dataset sync."""
    ds = db.query(Dataset).filter_by(slug=slug, is_active=True).first()
    if not ds:
        raise HTTPException(status_code=404, detail="Dataset not found.")

    sync_dataset(slug)
    record_audit_event(
        db,
        action="admin.trigger_sync",
        actor_id=current_user.id,
        actor_ip=get_client_ip(request),
        target_type="dataset",
        target_id=slug,
    )
    db.commit()
    return success_response(message=f"Sync triggered for '{slug}'.")


@router.get("/sync-logs")
def admin_sync_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Paginated sync execution logs with dataset slugs."""
    total = db.query(SyncLog).count()
    offset, limit = paginate(page, page_size)
    logs = db.query(SyncLog).order_by(SyncLog.started_at.desc()).offset(offset).limit(limit).all()
    return success_response(
        data=[
            {
                "id": log.id,
                "dataset_id": log.dataset_id,
                "dataset_slug": log.dataset.slug if log.dataset else None,
                "status": log.status,
                "records_before": log.records_before,
                "records_after": log.records_after,
                "error_message": log.error_message,
                "started_at": _iso_utc(log.started_at),
                "completed_at": _iso_utc(log.completed_at),
            }
            for log in logs
        ],
        count=len(logs),
        total=total,
        page=page,
    )


@router.get("/audit-logs")
def admin_audit_logs(
    action: Optional[str] = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Paginated security & administrative audit log."""
    q = db.query(AuditEvent)
    if action:
        q = q.filter(AuditEvent.action.ilike(f"%{action.strip()}%"))
    total = q.count()
    offset, limit = paginate(page, page_size)
    events = q.order_by(AuditEvent.created_at.desc()).offset(offset).limit(limit).all()
    return success_response(
        data=[
            {
                "id": e.id,
                "actor_id": e.actor_id,
                "actor_ip": e.actor_ip,
                "action": e.action,
                "target_type": e.target_type,
                "target_id": e.target_id,
                "detail": e.detail,
                "created_at": _iso_utc(e.created_at),
            }
            for e in events
        ],
        count=len(events),
        total=total,
        page=page,
    )


@router.get("/ai-status")
def admin_ai_status(current_user: User = Depends(require_role("admin"))):
    """Inspect masked AI provider key pool and rotation cooldown status."""
    return success_response(data=ai_router.status())


@router.get("/custom-apis")
def admin_list_custom_apis(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Inspect user-published URL-to-API endpoints."""
    q = db.query(CustomDataset).filter_by(is_active=True)
    total = q.count()
    offset, limit = paginate(page, page_size)
    rows = q.order_by(CustomDataset.created_at.desc()).offset(offset).limit(limit).all()
    return success_response(
        data=[
            {
                **r.to_dict(),
                "owner_email": r.user.email if r.user else None,
            }
            for r in rows
        ],
        count=len(rows),
        total=total,
        page=page,
    )
