"""Dedicated Aparat public JSON API resolver routed strictly through EgressGuardProxy."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

from lectra.ingestion.models import IngestionError, ResolvedMedia
from lectra.security.egress_proxy import EgressGuardProxy
from lectra.security.file_check import (
    FileSecurityError,
    sanitize_display_filename,
    validate_media_magic_bytes,
)
from lectra.security.url_policy import (
    UrlPolicyError,
    redact_url_for_log,
    sanitize_log_detail,
    validate_and_parse_url,
)

logger = logging.getLogger(__name__)

APARAT_API_URL = "https://www.aparat.com/api/fa/v1/video/video/show/videohash/{uid}"
_APARAT_UID_PATTERNS = (
    re.compile(r"^/v/([A-Za-z0-9_-]{3,32})(?:/|$)"),
    re.compile(r"^/embed/([A-Za-z0-9_-]{3,32})(?:/|$)"),
    re.compile(r"^/video/video/embed/videohash/([A-Za-z0-9_-]{3,32})(?:/|$)"),
)
_RES_RE = re.compile(r"(\d{2,4})\s*p\b", re.IGNORECASE)
_SIZE_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)")
_AUDIO_EXTS = (".m4a", ".mp3", ".aac", ".opus", ".ogg", ".wav")
_MAX_REDIRECTS = 5
_CHUNK_SIZE = 64 * 1024
_USER_AGENT = "Mozilla/5.0 (compatible; LectraBot/1.0)"


@dataclass(frozen=True)
class AparatStreamCandidate:
    profile: str
    urls: tuple[str, ...]
    priority: int  # 0=audio, 1=direct video (mp4/etc.), 2=hls m3u8
    resolution: int
    size_bytes_hint: int | None
    is_hls: bool


@dataclass(frozen=True)
class AparatVideoMetadata:
    uid: str
    title: str
    duration_sec: float | None
    candidates: tuple[AparatStreamCandidate, ...]


def extract_aparat_uid(url: str) -> str | None:
    """Extracts an Aparat videohash UID from standard, mobile, or embed URLs."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").rstrip(".").lower()
    if not (host == "aparat.com" or host.endswith(".aparat.com")):
        return None
    path = parsed.path or "/"
    if path.startswith("/live/"):
        return None
    for pat in _APARAT_UID_PATTERNS:
        m = pat.match(path)
        if m:
            return m.group(1)
    return None


def parse_aparat_duration(raw: Any) -> float | None:
    """Parses Aparat duration (seconds as int/float/string, or MM:SS / HH:MM:SS)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val >= 0 else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if val >= 0 else None
    except ValueError:
        pass
    parts = text.split(":")
    if len(parts) in (2, 3) and all(p.isdigit() for p in parts):
        nums = [int(p) for p in parts]
        if len(nums) == 2:
            return float(nums[0] * 60 + nums[1])
        return float(nums[0] * 3600 + nums[1] * 60 + nums[2])
    return None


def _parse_size_hint_bytes(raw: Any) -> int | None:
    """Best-effort parser for Aparat size field (numeric bytes or Persian/English MB/KB)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw) if raw > 0 else None
    text = str(raw).strip().lower()
    if not text:
        return None
    # Normalize Persian/Arabic digits if present
    text = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    m = _SIZE_NUM_RE.search(text)
    if not m:
        return None
    num = float(m.group(1))
    if any(u in text for u in ("gb", "گیگ")):
        return int(num * 1024 * 1024 * 1024)
    if any(u in text for u in ("mb", "مگ")):
        return int(num * 1024 * 1024)
    if any(u in text for u in ("kb", "کیلو")):
        return int(num * 1024)
    if num >= 1000:
        return int(num)
    return None


def _parse_resolution(profile: str, text: str, url: str) -> int:
    for source in (profile, text, url):
        m = _RES_RE.search(source)
        if m:
            return int(m.group(1))
    return 999_999


def _classify_stream(profile: str, text: str, url: str) -> tuple[int, bool]:
    path_low = urlparse(url).path.lower()
    meta_low = f"{profile} {text}".lower()
    if path_low.endswith(".m3u8") or "hls" in meta_low:
        return 2, True
    if "audio" in meta_low or path_low.endswith(_AUDIO_EXTS):
        return 0, False
    return 1, False


def _filter_safe_urls(raw_urls: list[str]) -> tuple[list[str], bool]:
    """Returns (safe_urls, saw_policy_block)."""
    safe: list[str] = []
    saw_block = False
    for u in raw_urls:
        if not isinstance(u, str) or not u.strip():
            continue
        try:
            parsed = validate_and_parse_url(u.strip())
            safe.append(parsed.raw)
        except UrlPolicyError:
            saw_block = True
    return safe, saw_block


def parse_aparat_api_payload(
    uid: str,
    payload: Any,
    *,
    max_duration_sec: int,
    max_filesize_mb: int,
) -> AparatVideoMetadata:
    """Validates Aparat API JSON and returns stream candidates ordered smallest/lowest first."""
    if not isinstance(payload, dict):
        raise IngestionError("FETCH_FAILED", f"Aparat API returned non-object payload for {uid}")

    data = payload.get("data")
    attrs = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(attrs, dict):
        raise IngestionError("FETCH_FAILED", f"Aparat API missing attributes for {uid}")

    deleted = attrs.get("deleted")
    if deleted is True or str(deleted).strip().lower() in {"1", "true", "yes"}:
        raise IngestionError("FETCH_FAILED", f"Aparat video {uid} is deleted or unavailable")

    is_live = attrs.get("is_live")
    if is_live is True or str(is_live).strip().lower() in {"1", "true", "yes"}:
        raise IngestionError("LIVE_STREAM_UNSUPPORTED", f"Aparat live stream rejected: {uid}")

    duration_sec = parse_aparat_duration(attrs.get("duration"))
    if duration_sec is not None and duration_sec > max_duration_sec:
        raise IngestionError(
            "TOO_LONG",
            f"Aparat video {uid} duration {duration_sec:.0f}s exceeds {max_duration_sec}s limit",
        )

    raw_title = attrs.get("title")
    title = raw_title.strip()[:120] if isinstance(raw_title, str) and raw_title.strip() else sanitize_display_filename("lecture", fallback="lecture")

    candidates: list[AparatStreamCandidate] = []
    saw_ssrf_block = False

    file_link_all = attrs.get("file_link_all")
    if isinstance(file_link_all, list):
        for entry in file_link_all:
            if not isinstance(entry, dict):
                continue
            profile = str(entry.get("profile") or "").strip()
            text = str(entry.get("text") or "").strip()
            raw_list: list[str] = []
            if isinstance(entry.get("urls"), list):
                raw_list.extend(str(u) for u in entry["urls"] if u)
            elif isinstance(entry.get("url"), str) and entry["url"].strip():
                raw_list.append(entry["url"])
            safe_urls, blocked = _filter_safe_urls(raw_list)
            saw_ssrf_block = saw_ssrf_block or blocked
            if not safe_urls:
                continue
            first_url = safe_urls[0]
            priority, is_hls = _classify_stream(profile, text, first_url)
            res = _parse_resolution(profile, text, first_url)
            size_hint = _parse_size_hint_bytes(entry.get("size"))
            candidates.append(
                AparatStreamCandidate(
                    profile=profile or text or "unknown",
                    urls=tuple(safe_urls),
                    priority=priority,
                    resolution=res,
                    size_bytes_hint=size_hint,
                    is_hls=is_hls,
                )
            )

    # Secondary fallback if file_link_all yielded nothing
    if not candidates:
        for key in ("file_link", "hls_link"):
            val = attrs.get(key)
            if not isinstance(val, str) or not val.strip():
                continue
            safe_urls, blocked = _filter_safe_urls([val])
            saw_ssrf_block = saw_ssrf_block or blocked
            if not safe_urls:
                continue
            u = safe_urls[0]
            priority, is_hls = _classify_stream(key, "", u)
            candidates.append(
                AparatStreamCandidate(
                    profile=key,
                    urls=tuple(safe_urls),
                    priority=priority,
                    resolution=_parse_resolution(key, "", u),
                    size_bytes_hint=None,
                    is_hls=is_hls,
                )
            )

    if not candidates:
        if saw_ssrf_block:
            raise IngestionError("SSRF_BLOCKED", f"Aparat returned only blocked media URLs for {uid}")
        raise IngestionError("FETCH_FAILED", f"Aparat API returned no playable streams for {uid}")

    # Prefer: audio (0) < direct mp4/video (1) < HLS (2), then lowest resolution, then smallest size hint.
    candidates.sort(
        key=lambda c: (
            c.priority,
            c.resolution,
            c.size_bytes_hint if c.size_bytes_hint is not None else float("inf"),
        )
    )

    max_bytes = max_filesize_mb * 1024 * 1024
    # If every single candidate declares an explicit size exceeding max_bytes, fail fast.
    if all(c.size_bytes_hint is not None and c.size_bytes_hint > max_bytes for c in candidates):
        raise IngestionError(
            "TOO_LARGE_URL",
            f"All Aparat streams for {uid} exceed {max_filesize_mb} MB limit",
        )

    return AparatVideoMetadata(
        uid=uid,
        title=title,
        duration_sec=duration_sec,
        candidates=tuple(candidates),
    )


def _guess_extension(url: str, content_type: str) -> str:
    path_low = urlparse(url).path.lower()
    for ext in (".mp4", ".m4a", ".mp3", ".aac", ".opus", ".ogg", ".webm", ".mkv", ".wav"):
        if path_low.endswith(ext):
            return ext
    ct = content_type.lower()
    if "mp4" in ct or "m4a" in ct:
        return ".mp4"
    if "mpeg" in ct:
        return ".mp3"
    if "webm" in ct:
        return ".webm"
    return ".bin"


class AparatApiResolver:
    """Resolves public Aparat videos via JSON API and streams the lowest-quality media safely."""

    def __init__(
        self,
        *,
        max_duration_sec: int = 9000,
        max_filesize_mb: int = 200,
        outbound_proxy_url: str = "",
        outbound_proxy_domains: tuple[str, ...] = (),
        allow_vpn_fake_ip: bool = False,
        preflight_timeout_sec: float = 45.0,
        download_timeout_sec: float = 600.0,
    ) -> None:
        self.max_duration_sec = max_duration_sec
        self.max_filesize_mb = max_filesize_mb
        self.outbound_proxy_url = outbound_proxy_url
        self.outbound_proxy_domains = outbound_proxy_domains
        self.allow_vpn_fake_ip = allow_vpn_fake_ip
        self.preflight_timeout_sec = preflight_timeout_sec
        self.download_timeout_sec = download_timeout_sec

    async def _fetch_with_safe_redirects(
        self,
        session: aiohttp.ClientSession,
        url: str,
        proxy_url: str,
    ) -> tuple[aiohttp.ClientResponse, str]:
        current = validate_and_parse_url(url).raw
        for _ in range(_MAX_REDIRECTS + 1):
            resp = await session.get(current, proxy=proxy_url, allow_redirects=False)
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                resp.release()
                if not location:
                    raise IngestionError("FETCH_FAILED", f"Redirect without Location from {redact_url_for_log(current)}")
                next_url = urljoin(current, location)
                try:
                    current = validate_and_parse_url(next_url).raw
                except UrlPolicyError as exc:
                    raise IngestionError(exc.code, exc.message) from exc
                continue
            return resp, current
        raise IngestionError("FETCH_FAILED", f"Too many redirects resolving {redact_url_for_log(url)}")

    async def _download_direct_stream(
        self,
        session: aiohttp.ClientSession,
        stream_url: str,
        proxy_url: str,
        job_dir: Path,
    ) -> Path:
        max_bytes = self.max_filesize_mb * 1024 * 1024
        resp, final_url = await self._fetch_with_safe_redirects(session, stream_url, proxy_url)
        dest: Path | None = None
        try:
            if resp.status in (401, 403):
                raise IngestionError("LMS_AUTH_REQUIRED", f"Aparat stream HTTP {resp.status}")
            if resp.status != 200:
                raise IngestionError("FETCH_FAILED", f"Aparat stream HTTP {resp.status}")

            content_type = resp.headers.get("Content-Type", "")
            if "text/html" in content_type.lower():
                raise IngestionError("FETCH_FAILED", f"Aparat stream returned HTML instead of media ({redact_url_for_log(final_url)})")

            cl_header = resp.headers.get("Content-Length")
            if cl_header and cl_header.isdigit() and int(cl_header) > max_bytes:
                raise IngestionError(
                    "TOO_LARGE_URL",
                    f"Aparat stream Content-Length {int(cl_header)} exceeds {self.max_filesize_mb} MB limit",
                )

            ext = _guess_extension(final_url, content_type)
            dest = job_dir / f"source{ext}"
            total = 0
            with dest.open("wb") as fh:
                async for chunk in resp.content.iter_chunked(_CHUNK_SIZE):
                    total += len(chunk)
                    if total > max_bytes:
                        raise IngestionError(
                            "TOO_LARGE_URL",
                            f"Aparat stream exceeded {self.max_filesize_mb} MB during download",
                        )
                    fh.write(chunk)
        except Exception:
            if dest is not None:
                dest.unlink(missing_ok=True)
            raise
        finally:
            resp.release()

        try:
            validate_media_magic_bytes(dest)
        except FileSecurityError as exc:
            dest.unlink(missing_ok=True)
            raise IngestionError("FETCH_FAILED", f"Aparat stream failed magic-byte validation: {exc.message}") from exc
        return dest

    async def resolve_and_download(
        self,
        url: str,
        uid: str,
        job_dir: Path,
        *,
        on_progress: Callable[[float, str], Awaitable[None]] | None = None,
        hls_downloader: Callable[[str, str, Path], Awaitable[Path]] | None = None,
    ) -> ResolvedMedia:
        api_url = APARAT_API_URL.format(uid=uid)
        safe_page_url = redact_url_for_log(url)
        job_dir.mkdir(parents=True, exist_ok=True)

        async with EgressGuardProxy(
            outbound_proxy_url=self.outbound_proxy_url,
            outbound_proxy_domains=self.outbound_proxy_domains,
            allow_vpn_fake_ip=self.allow_vpn_fake_ip,
        ) as guard:
            api_timeout = aiohttp.ClientTimeout(total=self.preflight_timeout_sec, connect=15)
            try:
                async with aiohttp.ClientSession(
                    timeout=api_timeout,
                    trust_env=False,
                    headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
                ) as api_session:
                    resp, _final = await self._fetch_with_safe_redirects(api_session, api_url, guard.url)
                    try:
                        if resp.status in (401, 403):
                            logger.warning(
                                "Aparat API rejected uid=%s status=%s url=%s",
                                uid, resp.status, safe_page_url,
                            )
                            raise IngestionError("LMS_AUTH_REQUIRED", f"Aparat API HTTP {resp.status} for {uid}")
                        if resp.status != 200:
                            logger.warning(
                                "Aparat API failed uid=%s status=%s url=%s",
                                uid, resp.status, safe_page_url,
                            )
                            raise IngestionError("FETCH_FAILED", f"Aparat API HTTP {resp.status} for {uid}", retryable=resp.status >= 500)
                        payload = await resp.json(content_type=None)
                    finally:
                        resp.release()
            except IngestionError:
                raise
            except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
                logger.warning(
                    "Aparat API request error uid=%s url=%s err=%s",
                    uid, safe_page_url, sanitize_log_detail(f"{type(exc).__name__}: {exc}"),
                )
                raise IngestionError("FETCH_FAILED", f"Aparat API error for {uid}: {type(exc).__name__}", retryable=True) from exc

            meta = parse_aparat_api_payload(
                uid,
                payload,
                max_duration_sec=self.max_duration_sec,
                max_filesize_mb=self.max_filesize_mb,
            )

            if on_progress is not None:
                await on_progress(20.0, "fetching")

            max_bytes = self.max_filesize_mb * 1024 * 1024
            dl_timeout = aiohttp.ClientTimeout(total=self.download_timeout_sec, connect=15)
            last_err: IngestionError | None = None

            async with aiohttp.ClientSession(
                timeout=dl_timeout,
                trust_env=False,
                headers={"User-Agent": _USER_AGENT},
            ) as dl_session:
                for cand in meta.candidates:
                    if cand.size_bytes_hint is not None and cand.size_bytes_hint > max_bytes:
                        logger.info(
                            "Skipping oversized Aparat profile=%s uid=%s hint_bytes=%d",
                            cand.profile, uid, cand.size_bytes_hint,
                        )
                        last_err = IngestionError(
                            "TOO_LARGE_URL",
                            f"Aparat profile {cand.profile} exceeds {self.max_filesize_mb} MB",
                        )
                        continue
                    for stream_url in cand.urls:
                        try:
                            if cand.is_hls:
                                if hls_downloader is None:
                                    last_err = IngestionError("FETCH_FAILED", "No HLS downloader configured")
                                    continue
                                media_path = await hls_downloader(stream_url, guard.url, job_dir)
                            else:
                                media_path = await self._download_direct_stream(
                                    dl_session, stream_url, guard.url, job_dir
                                )
                            logger.info(
                                "Aparat resolved uid=%s profile=%s dur=%s bytes=%d",
                                uid, cand.profile, meta.duration_sec, media_path.stat().st_size,
                            )
                            return ResolvedMedia(
                                local_path=media_path,
                                title=meta.title,
                                duration_sec=meta.duration_sec,
                                source_domain="aparat.com",
                                is_public_url=True,
                            )
                        except IngestionError as exc:
                            last_err = exc
                            logger.warning(
                                "Aparat stream failed uid=%s profile=%s code=%s url=%s detail=%s",
                                uid, cand.profile, exc.code, redact_url_for_log(stream_url), sanitize_log_detail(exc.message),
                            )
                            if exc.code in {"SSRF_BLOCKED", "TOO_LARGE_URL", "TOO_LONG", "LIVE_STREAM_UNSUPPORTED"}:
                                raise
                        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
                            last_err = IngestionError("FETCH_FAILED", f"Stream download error: {type(exc).__name__}", retryable=True)
                            logger.warning(
                                "Aparat stream I/O error uid=%s profile=%s url=%s err=%s",
                                uid, cand.profile, redact_url_for_log(stream_url), sanitize_log_detail(f"{type(exc).__name__}: {exc}"),
                            )

            raise last_err or IngestionError("FETCH_FAILED", f"All Aparat streams failed for {uid}", retryable=True)
