"""
OmniCore — AI Provider Router (Key Rotation + OpenRouter & Free NVIDIA NIM Failover)
Maintains a round-robin / health-aware pool of API keys across OpenRouter and NVIDIA NIM.
Automatically puts rate-limited or failing keys into temporary cooldown and fails over
seamlessly to the next key or secondary provider.
"""
from dataclasses import dataclass
import json
import logging
import threading
import time
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from config import settings

logger = logging.getLogger("omnicore.ai_router")


def _mask_key(raw: str) -> str:
    raw = (raw or "").strip()
    if len(raw) <= 10:
        return "***"
    return f"{raw[:6]}...{raw[-4:]}"


def _split_keys(single: Optional[str], multi: Optional[str]) -> List[str]:
    seen: list[str] = []
    for raw_block in (multi or "", single or ""):
        for item in raw_block.split(","):
            val = item.strip()
            if val and val not in seen:
                seen.append(val)
    return seen


@dataclass
class _KeySlot:
    provider: str
    raw_key: str
    masked_key: str
    cooldown_until: float = 0.0
    success_count: int = 0
    error_count: int = 0
    last_error: Optional[str] = None

    def in_cooldown(self) -> bool:
        return time.monotonic() < self.cooldown_until


class AIProviderRouter:
    """
    Stateless-friendly multi-key + multi-provider router.
    Rebuilds slot pools automatically if settings change (e.g., tests or runtime reload)
    while preserving health counters for unchanged keys.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._slots: Dict[str, List[_KeySlot]] = {"openrouter": [], "nvidia": []}
        self._rr_index: Dict[str, int] = {"openrouter": 0, "nvidia": 0}
        self._config_signature: Optional[tuple] = None

    def _sync_slots(self) -> None:
        or_keys = _split_keys(settings.OPENROUTER_API_KEY, settings.OPENROUTER_API_KEYS)
        nv_keys = _split_keys(settings.NVIDIA_API_KEY, settings.NVIDIA_API_KEYS)
        sig = (tuple(or_keys), tuple(nv_keys))

        with self._lock:
            if sig == self._config_signature:
                return
            existing_map = {
                (s.provider, s.raw_key): s
                for provider_slots in self._slots.values()
                for s in provider_slots
            }
            self._slots["openrouter"] = [
                existing_map.get(("openrouter", k)) or _KeySlot("openrouter", k, _mask_key(k))
                for k in or_keys
            ]
            self._slots["nvidia"] = [
                existing_map.get(("nvidia", k)) or _KeySlot("nvidia", k, _mask_key(k))
                for k in nv_keys
            ]
            self._config_signature = sig

    def _provider_order(self) -> List[str]:
        order = [p.strip().lower() for p in (settings.AI_PROVIDER_ORDER or "").split(",") if p.strip()]
        out = [p for p in order if p in ("openrouter", "nvidia")]
        for default_p in ("openrouter", "nvidia"):
            if default_p not in out:
                out.append(default_p)
        return out

    def _candidate_slots(self) -> List[_KeySlot]:
        self._sync_slots()
        ready: List[_KeySlot] = []
        cooled: List[_KeySlot] = []

        with self._lock:
            for provider in self._provider_order():
                pool = self._slots.get(provider, [])
                if not pool:
                    continue
                start = self._rr_index.get(provider, 0) % len(pool)
                rotated = pool[start:] + pool[:start]
                self._rr_index[provider] = (start + 1) % len(pool)
                for slot in rotated:
                    if slot.in_cooldown():
                        cooled.append(slot)
                    else:
                        ready.append(slot)

        # Prefer healthy slots first; fall back to cooled slots only if nothing else is available
        return ready + cooled

    def is_configured(self) -> bool:
        self._sync_slots()
        return any(bool(v) for v in self._slots.values())

    def _endpoint_and_headers(self, slot: _KeySlot) -> tuple[str, str, dict]:
        if slot.provider == "nvidia":
            base = settings.NVIDIA_BASE_URL.rstrip("/")
            model = settings.NVIDIA_MODEL
            headers = {
                "Authorization": f"Bearer {slot.raw_key}",
                "Content-Type": "application/json",
            }
            return f"{base}/chat/completions", model, headers

        base = settings.OPENROUTER_BASE_URL.rstrip("/")
        model = settings.OPENROUTER_MODEL
        headers = {
            "Authorization": f"Bearer {slot.raw_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": settings.PUBLIC_BASE_URL,
            "X-Title": "OmniCore BuildPilot",
        }
        return f"{base}/chat/completions", model, headers

    async def achat_with_meta(
        self,
        messages: list[dict],
        temperature: float = 0.2,
        max_tokens: int = 2500,
    ) -> dict[str, Any]:
        """Try active key slots across configured providers until one succeeds."""
        candidates = self._candidate_slots()
        if not candidates:
            raise ValueError("No AI provider keys configured (OPENROUTER_API_KEY / NVIDIA_API_KEY).")

        errors: list[str] = []
        async with httpx.AsyncClient(timeout=45.0) as client:
            for slot in candidates:
                url, model, headers = self._endpoint_and_headers(slot)
                payload = {
                    "model": model,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                    if resp.status_code in (401, 402, 403, 429) or resp.status_code >= 500:
                        msg = f"HTTP {resp.status_code}"
                        with self._lock:
                            slot.error_count += 1
                            slot.last_error = msg
                            slot.cooldown_until = time.monotonic() + settings.AI_COOLDOWN_SECONDS
                        errors.append(f"{slot.provider}({slot.masked_key}): {msg}")
                        logger.warning("AI key slot %s(%s) failed (%s); rotating.", slot.provider, slot.masked_key, msg)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    choices = data.get("choices", [])
                    if not choices:
                        raise ValueError("Empty AI choices")
                    content = (choices[0].get("message") or {}).get("content", "").strip()
                    if not content:
                        raise ValueError("Empty AI message content")
                    with self._lock:
                        slot.success_count += 1
                        slot.cooldown_until = 0.0
                        slot.last_error = None
                    return {
                        "content": content,
                        "provider": slot.provider,
                        "model": model,
                        "key_slot": slot.masked_key,
                    }
                except Exception as exc:
                    with self._lock:
                        slot.error_count += 1
                        slot.last_error = str(exc)[:120]
                        slot.cooldown_until = time.monotonic() + min(settings.AI_COOLDOWN_SECONDS, 60)
                    errors.append(f"{slot.provider}({slot.masked_key}): {exc}")
                    logger.warning("AI provider %s(%s) error: %s", slot.provider, slot.masked_key, exc)

        raise RuntimeError("All AI provider keys failed: " + "; ".join(errors[:4]))

    async def achat(
        self,
        messages: list[dict],
        temperature: float = 0.2,
        max_tokens: int = 2500,
    ) -> str:
        res = await self.achat_with_meta(messages, temperature=temperature, max_tokens=max_tokens)
        return res["content"]

    def status(self) -> dict[str, Any]:
        """Return sanitized health telemetry for the Admin Panel (never leaks raw keys)."""
        self._sync_slots()
        now = time.monotonic()
        providers = {}
        with self._lock:
            for pname in self._provider_order():
                pool = self._slots.get(pname, [])
                providers[pname] = {
                    "configured_keys": len(pool),
                    "model": settings.NVIDIA_MODEL if pname == "nvidia" else settings.OPENROUTER_MODEL,
                    "keys": [
                        {
                            "masked_key": s.masked_key,
                            "status": "cooldown" if now < s.cooldown_until else "healthy",
                            "cooldown_remaining_s": max(0, int(s.cooldown_until - now)),
                            "success_count": s.success_count,
                            "error_count": s.error_count,
                            "last_error": s.last_error,
                        }
                        for s in pool
                    ],
                }
        return {
            "configured": self.is_configured(),
            "provider_order": self._provider_order(),
            "providers": providers,
        }


ai_router = AIProviderRouter()
