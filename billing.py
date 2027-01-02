"""
OmniCore — Tier Quotas, Usage Metering & Verified Billing (Update 2 Phase 1)
Centralizes plan limits, enforces per-tier API/BuildPilot/custom-API quotas,
meters usage atomically per period, and handles verified Razorpay/Stripe checkout + webhooks.
"""
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import time
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, status
import httpx
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import get_current_session_user, record_audit_event
from config import settings
from database import get_db
from models import APIKey, BillingWebhookEvent, CustomDataset, Subscription, UsageCounter, User
from rate_limit import get_client_ip
from utils import success_response, utcnow

logger = logging.getLogger("omnicore.billing")

router = APIRouter(prefix="/billing", tags=["Billing & Quotas"])

_STRIPE_TOLERANCE_SECONDS = 300


def get_effective_plan(user: User) -> str:
    """Resolve user's effective enforcement tier (`exempt` bypasses paid caps)."""
    if user.is_test_user or user.role == "admin":
        return "exempt"
    tier = (user.plan_tier or "free").strip().lower()
    if tier == "max":
        return "enterprise"
    if tier in ("pro", "enterprise", "exempt"):
        return tier
    return "free"


def get_plan_catalog() -> dict[str, dict]:
    """Return authoritative tier definitions (reading dynamic free limits from settings)."""
    return {
        "free": {
            "name": "Free",
            "monthly_api_calls": settings.FREE_MONTHLY_API_CALLS,
            "daily_buildpilot_calls": settings.FREE_DAILY_BUILDPILOT_CALLS,
            "max_custom_apis": settings.FREE_CUSTOM_API_LIMIT,
            "max_page_size": 50,
            "max_api_keys": 3,
            "price_usd_monthly": 0,
            "price_inr_monthly": 0,
        },
        "pro": {
            "name": "Pro",
            "monthly_api_calls": 250_000,
            "daily_buildpilot_calls": 250,
            "max_custom_apis": 25,
            "max_page_size": 100,
            "max_api_keys": 5,
            "price_usd_monthly": 19,
            "price_inr_monthly": 1499,
        },
        "enterprise": {
            "name": "Enterprise",
            "monthly_api_calls": 2_500_000,
            "daily_buildpilot_calls": 2_000,
            "max_custom_apis": 200,
            "max_page_size": 100,
            "max_api_keys": 10,
            "price_usd_monthly": 79,
            "price_inr_monthly": 6499,
        },
        "exempt": {
            "name": "Exempt",
            "monthly_api_calls": None,
            "daily_buildpilot_calls": None,
            "max_custom_apis": None,
            "max_page_size": 100,
            "max_api_keys": 10,
            "price_usd_monthly": 0,
            "price_inr_monthly": 0,
        },
    }


def get_plan_limits(user: User) -> dict:
    """Return quota limits dictionary for the given user."""
    catalog = get_plan_catalog()
    return catalog[get_effective_plan(user)]


def _period_key(metric: str) -> str:
    now = utcnow()
    if metric == "buildpilot_calls":
        return now.strftime("%Y-%m-%d")
    return now.strftime("%Y-%m")


def _limit_key_for_metric(metric: str) -> str:
    if metric == "buildpilot_calls":
        return "daily_buildpilot_calls"
    return "monthly_api_calls"


def check_and_increment_usage(db: Session, user: User, metric: str) -> int:
    """
    Enforce tier quota for `metric` ('api_calls' or 'buildpilot_calls') and atomically increment counter.
    Exempt users (1 test user, admins, 'exempt' tier) are metered cleanly without being blocked.
    """
    limits = get_plan_limits(user)
    limit_val = limits.get(_limit_key_for_metric(metric))
    period = _period_key(metric)

    existing = (
        db.query(UsageCounter)
        .filter_by(user_id=user.id, metric=metric, period_key=period)
        .first()
    )
    current = existing.count if existing else 0

    if limit_val is not None and not user.is_subscription_exempt and current >= limit_val:
        label = "Daily BuildPilot AI" if metric == "buildpilot_calls" else "Monthly API call"
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"{label} quota exceeded ({current}/{limit_val} on {get_effective_plan(user)} tier). Upgrade to Pro for higher limits.",
        )

    now = utcnow()
    updated = (
        db.query(UsageCounter)
        .filter_by(user_id=user.id, metric=metric, period_key=period)
        .update({UsageCounter.count: UsageCounter.count + 1, UsageCounter.updated_at: now}, synchronize_session=False)
    )
    if updated:
        db.commit()
        return current + 1

    try:
        counter = UsageCounter(user_id=user.id, metric=metric, period_key=period, count=1, updated_at=now)
        db.add(counter)
        db.commit()
        return 1
    except IntegrityError:
        db.rollback()
        db.query(UsageCounter).filter_by(user_id=user.id, metric=metric, period_key=period).update(
            {UsageCounter.count: UsageCounter.count + 1, UsageCounter.updated_at: now},
            synchronize_session=False,
        )
        db.commit()
        row = db.query(UsageCounter).filter_by(user_id=user.id, metric=metric, period_key=period).first()
        return row.count if row else 1


def enforce_page_size(user: User, page_size: int) -> None:
    """Enforce tier maximum page_size for dataset data endpoints."""
    if user.is_subscription_exempt:
        return
    max_ps = get_plan_limits(user)["max_page_size"]
    if page_size > max_ps:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Current plan allows up to {max_ps} rows per request (requested {page_size}). Upgrade to Pro for up to 100 rows.",
        )


def enforce_custom_api_limit(db: Session, user: User) -> None:
    """Enforce tier limit on active published URL-to-API custom datasets."""
    if user.is_subscription_exempt:
        return
    max_apis = get_plan_limits(user)["max_custom_apis"]
    if max_apis is None:
        return
    active_count = db.query(CustomDataset).filter_by(user_id=user.id, is_active=True).count()
    if active_count >= max_apis:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{get_effective_plan(user).title()} tier allows up to {max_apis} custom URL-to-API endpoints.",
        )


def enforce_api_key_limit(db: Session, user: User) -> None:
    """Enforce tier limit on active API keys."""
    max_keys = get_plan_limits(user)["max_api_keys"]
    existing = db.query(APIKey).filter_by(user_id=user.id, is_active=True).count()
    if existing >= max_keys:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum of {max_keys} active API keys allowed on {get_effective_plan(user)} tier. Revoke an existing key or upgrade.",
        )


def get_user_usage_summary(db: Session, user: User) -> dict:
    """Return user's effective tier, limits, and active period counters."""
    api_period = _period_key("api_calls")
    bp_period = _period_key("buildpilot_calls")

    rows = (
        db.query(UsageCounter)
        .filter(
            UsageCounter.user_id == user.id,
            UsageCounter.period_key.in_([api_period, bp_period]),
        )
        .all()
    )
    by_metric = {(r.metric, r.period_key): r.count for r in rows}

    custom_apis_active = db.query(CustomDataset).filter_by(user_id=user.id, is_active=True).count()
    api_keys_active = db.query(APIKey).filter_by(user_id=user.id, is_active=True).count()
    sub = db.query(Subscription).filter_by(user_id=user.id).first()

    return {
        "plan_tier": user.plan_tier,
        "effective_plan": get_effective_plan(user),
        "is_test_user": bool(user.is_test_user),
        "is_subscription_exempt": user.is_subscription_exempt,
        "limits": get_plan_limits(user),
        "usage": {
            "api_calls_month": by_metric.get(("api_calls", api_period), 0),
            "buildpilot_calls_today": by_metric.get(("buildpilot_calls", bp_period), 0),
            "custom_apis_active": custom_apis_active,
            "api_keys_active": api_keys_active,
            "month_period": api_period,
            "day_period": bp_period,
        },
        "subscription": (
            {
                "provider": sub.provider,
                "status": sub.status,
                "plan_tier": sub.plan_tier,
                "cancel_at_period_end": bool(sub.cancel_at_period_end),
                "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
            }
            if sub
            else None
        ),
    }


def _billing_provider_configured() -> tuple[str, bool]:
    provider = (settings.BILLING_PROVIDER or "razorpay").strip().lower()
    if provider == "stripe":
        ok = bool(settings.STRIPE_SECRET_KEY and settings.STRIPE_PRICE_PRO)
        return "stripe", ok
    ok = bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET and settings.RAZORPAY_PLAN_PRO)
    return "razorpay", ok


def _validate_redirect_url(raw_url: Optional[str], fallback: str) -> str:
    """Prevent open-redirect abuse by allowing only trusted OmniCore frontend origins."""
    if not raw_url:
        return fallback
    parsed = urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid redirect URL.")
    candidate_origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    trusted = {o.rstrip("/").lower() for o in settings.allowed_origins_list}
    pub = settings.PUBLIC_BASE_URL.rstrip("/").lower()
    if pub:
        trusted.add(pub)
    if candidate_origin not in trusted:
        raise HTTPException(status_code=400, detail="Redirect URL origin is not allowed.")
    return raw_url.strip()


# ── Billing Routes ────────────────────────────────────────────────────────────

class CheckoutRequest(BaseModel):
    plan_tier: str = Field(..., pattern="^(pro|max|enterprise)$")
    success_url: Optional[str] = Field(None, max_length=500)
    cancel_url: Optional[str] = Field(None, max_length=500)


@router.get("/plans")
def list_plans():
    """List available subscription tiers and quota limits."""
    catalog = get_plan_catalog()
    provider, configured = _billing_provider_configured()
    return success_response(
        data={
            "provider": provider,
            "checkout_configured": configured,
            "plans": {k: catalog[k] for k in ("free", "pro", "enterprise")},
        }
    )


@router.get("/status")
def billing_status(
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Return authenticated user's active plan, quota limits, and period usage."""
    return success_response(data=get_user_usage_summary(db, current_user))


@router.post("/checkout")
def create_checkout(
    request: Request,
    body: CheckoutRequest,
    current_user: User = Depends(get_current_session_user),
    db: Session = Depends(get_db),
):
    """Create a hosted Razorpay Subscription or Stripe Checkout session for Pro/Enterprise upgrade."""
    if current_user.is_test_user or (current_user.plan_tier or "").lower() == "exempt":
        raise HTTPException(status_code=400, detail="Subscription-exempt accounts do not require paid checkout.")

    provider, configured = _billing_provider_configured()
    if settings.DESKTOP_MODE and not configured:
        raise HTTPException(
            status_code=503,
            detail="Billing checkout requires cloud account authentication (coming in Update 2 Phase 2).",
        )
    if not configured:
        raise HTTPException(
            status_code=503,
            detail="Billing provider is not configured on this server yet.",
        )

    base = settings.PUBLIC_BASE_URL.rstrip("/")
    success_url = _validate_redirect_url(body.success_url, f"{base}/#/dashboard?billing=success")
    cancel_url = _validate_redirect_url(body.cancel_url, f"{base}/#/dashboard?billing=cancelled")

    ext_sub_id: Optional[str] = None
    ext_cust_id: Optional[str] = None
    checkout_url: Optional[str] = None

    if provider == "stripe":
        price_id = settings.STRIPE_PRICE_PRO if body.plan_tier == "pro" else settings.STRIPE_PRICE_ENTERPRISE
        if not price_id:
            raise HTTPException(status_code=503, detail=f"Stripe price ID for '{body.plan_tier}' is not configured.")
        resp = httpx.post(
            "https://api.stripe.com/v1/checkout/sessions",
            auth=(settings.STRIPE_SECRET_KEY or "", ""),
            data={
                "mode": "subscription",
                "success_url": success_url,
                "cancel_url": cancel_url,
                "client_reference_id": current_user.id,
                "customer_email": current_user.email,
                "line_items[0][price]": price_id,
                "line_items[0][quantity]": "1",
                "metadata[user_id]": current_user.id,
                "metadata[plan_tier]": body.plan_tier,
            },
            timeout=15.0,
        )
        if resp.status_code >= 400:
            logger.error("Stripe checkout failed (%s): %s", resp.status_code, resp.text[:300])
            raise HTTPException(status_code=502, detail="Unable to initialize Stripe checkout session.")
        payload = resp.json()
        checkout_url = payload.get("url")
        ext_sub_id = payload.get("subscription") or payload.get("id")
        ext_cust_id = payload.get("customer")
    else:
        plan_id = settings.RAZORPAY_PLAN_PRO if body.plan_tier == "pro" else settings.RAZORPAY_PLAN_ENTERPRISE
        if not plan_id:
            raise HTTPException(status_code=503, detail=f"Razorpay plan ID for '{body.plan_tier}' is not configured.")
        resp = httpx.post(
            "https://api.razorpay.com/v1/subscriptions",
            auth=(settings.RAZORPAY_KEY_ID or "", settings.RAZORPAY_KEY_SECRET or ""),
            json={
                "plan_id": plan_id,
                "total_count": 120,
                "customer_notify": 1,
                "notes": {"user_id": current_user.id, "plan_tier": body.plan_tier, "email": current_user.email},
            },
            timeout=15.0,
        )
        if resp.status_code >= 400:
            logger.error("Razorpay subscription creation failed (%s): %s", resp.status_code, resp.text[:300])
            raise HTTPException(status_code=502, detail="Unable to initialize Razorpay subscription.")
        payload = resp.json()
        ext_sub_id = payload.get("id")
        ext_cust_id = payload.get("customer_id")
        checkout_url = payload.get("short_url")

    sub = db.query(Subscription).filter_by(user_id=current_user.id).first()
    if not sub:
        sub = Subscription(user_id=current_user.id)
        db.add(sub)
    sub.provider = provider
    sub.external_subscription_id = ext_sub_id
    sub.external_customer_id = ext_cust_id
    sub.plan_tier = body.plan_tier
    sub.status = "pending"
    record_audit_event(
        db,
        action="billing.checkout_created",
        actor_id=current_user.id,
        actor_ip=get_client_ip(request),
        target_type="subscription",
        target_id=ext_sub_id or current_user.id,
        detail=json.dumps({"provider": provider, "plan_tier": body.plan_tier}),
    )
    db.commit()

    return success_response(
        data={
            "provider": provider,
            "plan_tier": body.plan_tier,
            "subscription_id": ext_sub_id,
            "checkout_url": checkout_url,
        }
    )


def _apply_subscription_event(
    db: Session,
    *,
    provider: str,
    event_id: str,
    event_type: str,
    user_id: Optional[str],
    ext_sub_id: Optional[str],
    ext_cust_id: Optional[str],
    target_plan: Optional[str],
    new_status: str,
    period_end_ts: Optional[int],
    ip_addr: Optional[str],
) -> dict:
    """Idempotently process verified subscription state transitions."""
    already = db.query(BillingWebhookEvent).filter_by(event_id=event_id).first()
    if already:
        return {"received": True, "duplicate": True, "event_id": event_id}

    user: Optional[User] = None
    sub: Optional[Subscription] = None

    if user_id:
        user = db.query(User).filter_by(id=user_id).first()
    if not user and ext_sub_id:
        sub = db.query(Subscription).filter_by(external_subscription_id=ext_sub_id).first()
        if sub:
            user = db.query(User).filter_by(id=sub.user_id).first()

    if not user:
        db.add(
            BillingWebhookEvent(
                provider=provider,
                event_id=event_id,
                event_type=event_type,
                user_id=None,
                status="ignored",
            )
        )
        db.commit()
        return {"received": True, "ignored": True, "reason": "user_not_found"}

    if not sub:
        sub = db.query(Subscription).filter_by(user_id=user.id).first()
        if not sub:
            sub = Subscription(user_id=user.id)
            db.add(sub)

    sub.provider = provider
    if ext_sub_id:
        sub.external_subscription_id = ext_sub_id
    if ext_cust_id:
        sub.external_customer_id = ext_cust_id
    sub.status = new_status
    if period_end_ts:
        sub.current_period_end = datetime.fromtimestamp(int(period_end_ts), tz=timezone.utc)

    # Preserve single subscription-exempt test user & admin exemption strictly
    if target_plan and not user.is_test_user:
        if target_plan in ("free", "pro", "enterprise"):
            user.plan_tier = target_plan
            sub.plan_tier = target_plan

    db.add(
        BillingWebhookEvent(
            provider=provider,
            event_id=event_id,
            event_type=event_type,
            user_id=user.id,
            status="processed",
        )
    )
    record_audit_event(
        db,
        action="billing.plan_updated",
        actor_id=user.id,
        actor_ip=ip_addr,
        target_type="user",
        target_id=user.id,
        detail=json.dumps({"provider": provider, "event_type": event_type, "plan_tier": user.plan_tier, "status": new_status}),
    )
    db.commit()
    return {"received": True, "duplicate": False, "plan_tier": user.plan_tier, "status": new_status}


def _verify_stripe_signature(raw_body: bytes, sig_header: str, secret: str) -> None:
    parts = {}
    v1_sigs: list[str] = []
    for item in (sig_header or "").split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        k, v = k.strip(), v.strip()
        if k == "v1":
            v1_sigs.append(v)
        else:
            parts[k] = v

    ts_str = parts.get("t", "")
    if not ts_str or not v1_sigs:
        raise HTTPException(status_code=400, detail="Invalid Stripe signature header.")
    try:
        ts_val = int(ts_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid Stripe signature timestamp.")
    if abs(int(time.time()) - ts_val) > _STRIPE_TOLERANCE_SECONDS:
        raise HTTPException(status_code=400, detail="Stripe webhook timestamp outside tolerance window.")

    signed_payload = f"{ts_val}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, cand) for cand in v1_sigs):
        raise HTTPException(status_code=401, detail="Invalid Stripe webhook signature.")


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    """Verify Stripe HMAC signature, guard replay, and transition subscription tier."""
    if not settings.STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Stripe webhook secret not configured.")

    raw_body = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    ip_addr = get_client_ip(request)
    try:
        _verify_stripe_signature(raw_body, sig_header, settings.STRIPE_WEBHOOK_SECRET)
    except HTTPException as exc:
        record_audit_event(db, action="billing.webhook_rejected", actor_ip=ip_addr, detail=f"stripe: {exc.detail}")
        db.commit()
        raise

    event = json.loads(raw_body.decode("utf-8"))
    event_id = str(event.get("id") or hashlib.sha256(raw_body).hexdigest())
    event_type = str(event.get("type") or "")
    obj = (event.get("data") or {}).get("object") or {}
    meta = obj.get("metadata") or {}

    user_id = obj.get("client_reference_id") or meta.get("user_id")
    ext_sub_id = obj.get("subscription") if obj.get("object") == "checkout.session" else obj.get("id")
    ext_cust_id = obj.get("customer")
    period_end = obj.get("current_period_end")
    plan_from_meta = (meta.get("plan_tier") or "pro").lower()
    if plan_from_meta not in ("pro", "enterprise"):
        plan_from_meta = "pro"

    if event_type in ("checkout.session.completed", "invoice.paid"):
        return _apply_subscription_event(
            db,
            provider="stripe",
            event_id=event_id,
            event_type=event_type,
            user_id=user_id,
            ext_sub_id=ext_sub_id,
            ext_cust_id=ext_cust_id,
            target_plan=plan_from_meta,
            new_status="active",
            period_end_ts=period_end,
            ip_addr=ip_addr,
        )
    if event_type in ("customer.subscription.deleted", "invoice.payment_failed"):
        is_del = event_type == "customer.subscription.deleted"
        return _apply_subscription_event(
            db,
            provider="stripe",
            event_id=event_id,
            event_type=event_type,
            user_id=user_id,
            ext_sub_id=ext_sub_id,
            ext_cust_id=ext_cust_id,
            target_plan="free" if is_del else None,
            new_status="cancelled" if is_del else "past_due",
            period_end_ts=period_end,
            ip_addr=ip_addr,
        )

    return {"received": True, "ignored": True, "event_type": event_type}


@router.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request, db: Session = Depends(get_db)):
    """Verify Razorpay HMAC-SHA256 webhook signature, guard replay, and update tier."""
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Razorpay webhook secret not configured.")

    raw_body = await request.body()
    sig = request.headers.get("x-razorpay-signature", "").strip()
    ip_addr = get_client_ip(request)
    expected = hmac.new(settings.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    if not sig or not hmac.compare_digest(expected, sig):
        record_audit_event(db, action="billing.webhook_rejected", actor_ip=ip_addr, detail="razorpay: invalid signature")
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid Razorpay webhook signature.")

    event = json.loads(raw_body.decode("utf-8"))
    event_id = request.headers.get("x-razorpay-event-id") or hashlib.sha256(raw_body).hexdigest()
    event_type = str(event.get("event") or "")
    sub_entity = (((event.get("payload") or {}).get("subscription") or {}).get("entity")) or {}
    notes = sub_entity.get("notes") or {}

    user_id = notes.get("user_id")
    ext_sub_id = sub_entity.get("id")
    ext_cust_id = sub_entity.get("customer_id")
    period_end = sub_entity.get("current_end")
    plan_from_notes = (notes.get("plan_tier") or "pro").lower()
    if plan_from_notes not in ("pro", "enterprise"):
        plan_from_notes = "pro"

    if event_type in ("subscription.activated", "subscription.charged"):
        return _apply_subscription_event(
            db,
            provider="razorpay",
            event_id=event_id,
            event_type=event_type,
            user_id=user_id,
            ext_sub_id=ext_sub_id,
            ext_cust_id=ext_cust_id,
            target_plan=plan_from_notes,
            new_status="active",
            period_end_ts=period_end,
            ip_addr=ip_addr,
        )
    if event_type in ("subscription.halted", "subscription.cancelled", "subscription.completed"):
        downgrade = event_type in ("subscription.cancelled", "subscription.completed")
        return _apply_subscription_event(
            db,
            provider="razorpay",
            event_id=event_id,
            event_type=event_type,
            user_id=user_id,
            ext_sub_id=ext_sub_id,
            ext_cust_id=ext_cust_id,
            target_plan="free" if downgrade else None,
            new_status="cancelled" if downgrade else "past_due",
            period_end_ts=period_end,
            ip_addr=ip_addr,
        )

    return {"received": True, "ignored": True, "event_type": event_type}
