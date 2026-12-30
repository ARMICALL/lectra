"""Cache key normalization, sensitive-URL privacy bypass, and cancellable Singleflight."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from urllib.parse import parse_qsl, urlencode, urlparse

from lectra.security.url_policy import TRACKING_QUERY_PARAMS, canonicalize_url

SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "auth",
        "key",
        "api_key",
        "sig",
        "signature",
        "password",
        "passwd",
        "session",
        "jwt",
        "access_token",
        "expires",
        "x-amz-signature",
        "x-goog-signature",
        "wmsauthsign",
    }
)


def is_sensitive_url(url: str) -> bool:
    """Returns True if URL carries userinfo or any auth/signed query parameter."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return True
    if parsed.username is not None or parsed.password is not None:
        return True
    for k, _v in parse_qsl(parsed.query, keep_blank_values=True):
        if k.strip().lower() in SENSITIVE_QUERY_KEYS:
            return True
    return False


def make_url_cache_key(url: str) -> tuple[str | None, str | None]:
    """Returns (cache_key, bypass_reason). Sensitive/signed URLs always bypass the cache."""
    if is_sensitive_url(url):
        return None, "sensitive_url"
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host or parsed.scheme.lower() not in {"http", "https"}:
        return None, "invalid_url"
    # Reuse canonicalize_url (also handle any extra utm_* params cleanly)
    filtered = sorted(
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
    )
    clean_url = f"{parsed.scheme.lower()}://{host}{parsed.path or '/'}"
    if filtered:
        clean_url += "?" + urlencode(filtered)
    _canon, digest = canonicalize_url(clean_url)
    return f"url:{digest}", None


def make_telegram_cache_key(file_unique_id: str | None) -> str | None:
    """Returns stable shared cache key for forwarded/uploaded Telegram media."""
    uid = (file_unique_id or "").strip()
    if not uid or len(uid) > 128:
        return None
    return f"tg:{uid}"


def key_prefix(cache_key: str) -> str:
    """Returns a concise, log-safe cache key prefix."""
    return cache_key[:16]


def hash_copy_audio_sha(cache_key: str, version: str, user_id: int, job_id: int) -> str:
    """Generates a unique per-user audio_sha256 for Copy-on-Hit cloned transcripts."""
    raw = f"copy:{cache_key}:{version}:{user_id}:{job_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SingleflightRegistry:
    """Tracks in-flight cacheable keys so concurrent users share one pipeline execution."""

    def __init__(self) -> None:
        self._inflight: dict[tuple[str, str], asyncio.Future[bool]] = {}
        self._lock = asyncio.Lock()

    async def try_acquire(self, key: tuple[str, str]) -> tuple[bool, asyncio.Future[bool]]:
        """Returns (is_leader, future). Leader must call resolve() when finished."""
        async with self._lock:
            existing = self._inflight.get(key)
            if existing is not None and not existing.done():
                return False, existing
            fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self._inflight[key] = fut
            return True, fut

    async def resolve(
        self, key: tuple[str, str], fut: asyncio.Future[bool], *, populated: bool
    ) -> None:
        """Resolves leader future and unregisters key so waiters wake cleanly."""
        async with self._lock:
            if not fut.done():
                fut.set_result(populated)
            if self._inflight.get(key) is fut:
                self._inflight.pop(key, None)

    async def wait_cancellable(
        self,
        fut: asyncio.Future[bool],
        *,
        is_cancelled: Callable[[], bool],
        poll_sec: float = 0.2,
    ) -> bool | None:
        """Waits for leader completion; returns None immediately if waiter cancelled."""
        while not fut.done():
            if is_cancelled():
                return None
            try:
                return await asyncio.wait_for(asyncio.shield(fut), timeout=poll_sec)
            except TimeoutError:
                continue
        if is_cancelled():
            return None
        return fut.result()
