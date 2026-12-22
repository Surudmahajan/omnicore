"""
OmniCore — Rate Limiter & Trusted Client IP Helper
Provides a shared slowapi Limiter instance and proxy-safe IP resolution.
"""
import logging
from fastapi import Request
from slowapi import Limiter

from config import settings

logger = logging.getLogger("omnicore.ratelimit")


def get_client_ip(request: Request) -> str:
    """
    Resolve client IP safely. Only trust X-Forwarded-For when the immediate
    peer IP is in TRUSTED_PROXIES (or explicitly '*' in controlled cloud ingress).
    """
    peer_ip = request.client.host if request.client else "127.0.0.1"
    trusted = settings.trusted_proxies_list
    if "*" in trusted or peer_ip in trusted:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[0].strip()
    return peer_ip


limiter = Limiter(
    key_func=get_client_ip,
    enabled=settings.RATE_LIMIT_ENABLED,
)
