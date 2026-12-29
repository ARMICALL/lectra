"""Dedicated BigBlueButton (BBB) playback resolver routed strictly through EgressGuardProxy."""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiohttp

from lectra.ingestion.models import IngestionError, ResolvedMedia
from lectra.security.egress_proxy import EgressGuardProxy
from lectra.security.file_check import (
    FileSecurityError,
    sanitize_display_filename,
    sniff_media_type,
    validate_media_magic_bytes,
)
from lectra.security.url_policy import (
    UrlPolicyError,
    redact_url_for_log,
    sanitize_log_detail,
    validate_and_parse_url,
)

logger = logging.getLogger(__name__)

_BBB_PATH_RE = re.compile(
    r"^/playback/presentation/(\d+\.\d+(?:\.\d+)?)/([A-Za-z0-9._-]{4,128})(?:/|$)"
)
_MAX_REDIRECTS = 5
_MAX_METADATA_BYTES = 2 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_USER_AGENT = "Mozilla/5.0 (compatible; LectraBot/1.0)"
_STREAM_CANDIDATES = (
    ("video/webcams.webm", ".webm"),
    ("video/webcams.mp4", ".mp4"),
    ("deskshare/deskshare.webm", ".webm"),
    ("deskshare/deskshare.mp4", ".mp4"),
)
_ACCEPTED_CONTENT_TYPES = frozenset(
    {
        "",
        "video/webm",
        "audio/webm",
        "video/mp4",
        "audio/mp4",
        "application/octet-stream",
    }
)


def _norm_content_type(raw: str | None) -> str:
    return (raw or "").split(";", 1)[0].strip().lower()


def _parse_content_length(raw: str | None) -> int | None:
    if raw is None:
        return None
    stripped = raw.strip()
    return int(stripped) if stripped.isdigit() else None


@dataclass(frozen=True)
class BBBRecordingRef:
    origin: str
    version: str
    meeting_id: str
    source_domain: str


@dataclass(frozen=True)
class BBBMetadata:
    meeting_id: str
    title: str
    duration_sec: float | None


def extract_bbb_ref(url: str) -> BBBRecordingRef | None:
    """Extracts origin, playback version, and meeting_id from a BBB playback URL."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        return None
    m = _BBB_PATH_RE.match(parsed.path or "/")
    if not m:
        return None
    version, meeting_id = m.group(1), m.group(2)
    if ".." in meeting_id or "/" in meeting_id or "\\" in meeting_id:
        return None
    host_part = f"[{host}]" if ":" in host else host
    try:
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if scheme == "https" else 80
    origin = (
        f"{scheme}://{host_part}:{port}"
        if port and port != default_port
        else f"{scheme}://{host_part}"
    )
    return BBBRecordingRef(
        origin=origin,
        version=version,
        meeting_id=meeting_id,
        source_domain=host,
    )


def _find_text(root: ET.Element, path: str) -> str | None:
    elem = root.find(path)
    if elem is None or elem.text is None:
        return None
    text = elem.text.strip()
    return text or None


def _parse_number(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    return val if val >= 0 else None


def parse_bbb_metadata_xml(
    meeting_id: str,
    xml_bytes: bytes,
    *,
    max_duration_sec: int,
) -> BBBMetadata:
    """Safely parses BBB metadata.xml and enforces max duration before downloading."""
    if not xml_bytes:
        raise IngestionError("FETCH_FAILED", f"Empty BBB metadata.xml for {meeting_id}")
    if len(xml_bytes) > _MAX_METADATA_BYTES:
        raise IngestionError("FETCH_FAILED", f"BBB metadata.xml too large for {meeting_id}")

    low_head = xml_bytes.lower()
    if b"<!doctype" in low_head or b"<!entity" in low_head:
        raise IngestionError("FETCH_FAILED", f"Unsafe XML declaration in BBB metadata for {meeting_id}")

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise IngestionError("FETCH_FAILED", f"Invalid BBB metadata.xml for {meeting_id}") from exc

    published = _find_text(root, "published")
    if published is not None and published.lower() in {"false", "0", "no"}:
        raise IngestionError("FETCH_FAILED", f"BBB recording {meeting_id} is unpublished")

    raw_title = (
        _find_text(root, "meta/meetingName")
        or _find_text(root, "meta/bbb-recording-name")
        or _find_text(root, "meta/name")
    )
    title = (
        raw_title[:120]
        if raw_title
        else sanitize_display_filename("lecture", fallback="lecture")
    )

    duration_sec: float | None = None
    pb_dur_ms = _parse_number(_find_text(root, "playback/duration"))
    if pb_dur_ms is not None and pb_dur_ms > 0:
        duration_sec = pb_dur_ms / 1000.0
    else:
        start_ms = _parse_number(_find_text(root, "start_time"))
        end_ms = _parse_number(_find_text(root, "end_time"))
        if start_ms is not None and end_ms is not None and end_ms > start_ms:
            duration_sec = (end_ms - start_ms) / 1000.0

    if duration_sec is not None and duration_sec > max_duration_sec:
        raise IngestionError(
            "TOO_LONG",
            f"BBB recording {meeting_id} duration {duration_sec:.0f}s exceeds {max_duration_sec}s limit",
        )

    return BBBMetadata(meeting_id=meeting_id, title=title, duration_sec=duration_sec)


class BBBPlaybackResolver:
    """Resolves public BigBlueButton 2.x playback recordings via EgressGuardProxy."""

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

    async def _request_with_safe_redirects(
        self,
        session: aiohttp.ClientSession,
        url: str,
        proxy_url: str,
        *,
        method: str = "GET",
    ) -> tuple[aiohttp.ClientResponse, str]:
        try:
            current = validate_and_parse_url(url).raw
        except UrlPolicyError as exc:
            raise IngestionError(exc.code, exc.message) from exc
        for _ in range(_MAX_REDIRECTS + 1):
            resp = await session.request(method, current, proxy=proxy_url, allow_redirects=False)
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                resp.release()
                if not location:
                    raise IngestionError(
                        "FETCH_FAILED",
                        f"Redirect without Location from {redact_url_for_log(current)}",
                    )
                next_url = urljoin(current, location)
                try:
                    current = validate_and_parse_url(next_url).raw
                except UrlPolicyError as exc:
                    raise IngestionError(exc.code, exc.message) from exc
                continue
            return resp, current
        raise IngestionError("FETCH_FAILED", f"Too many redirects resolving {redact_url_for_log(url)}")

    async def _fetch_metadata(
        self,
        session: aiohttp.ClientSession,
        ref: BBBRecordingRef,
        proxy_url: str,
    ) -> BBBMetadata:
        meta_url = f"{ref.origin}/presentation/{ref.meeting_id}/metadata.xml"
        safe_meta_url = redact_url_for_log(meta_url)
        try:
            resp, _final = await self._request_with_safe_redirects(
                session, meta_url, proxy_url, method="GET"
            )
        except IngestionError:
            raise
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            logger.warning(
                "BBB metadata request error meeting=%s url=%s err=%s",
                ref.meeting_id,
                safe_meta_url,
                sanitize_log_detail(f"{type(exc).__name__}: {exc}"),
            )
            raise IngestionError(
                "FETCH_FAILED",
                f"BBB metadata error for {ref.meeting_id}: {type(exc).__name__}",
                retryable=True,
            ) from exc

        try:
            if resp.status in (401, 403):
                logger.warning(
                    "BBB metadata auth rejected meeting=%s status=%s url=%s",
                    ref.meeting_id,
                    resp.status,
                    safe_meta_url,
                )
                raise IngestionError(
                    "LMS_AUTH_REQUIRED",
                    f"BBB metadata HTTP {resp.status} for {ref.meeting_id}",
                )
            if resp.status != 200:
                logger.warning(
                    "BBB metadata failed meeting=%s status=%s url=%s",
                    ref.meeting_id,
                    resp.status,
                    safe_meta_url,
                )
                raise IngestionError(
                    "FETCH_FAILED",
                    f"BBB metadata HTTP {resp.status} for {ref.meeting_id}",
                    retryable=resp.status >= 500,
                )
            cl_header = resp.headers.get("Content-Length")
            if cl_header and cl_header.isdigit() and int(cl_header) > _MAX_METADATA_BYTES:
                raise IngestionError("FETCH_FAILED", f"BBB metadata.xml too large for {ref.meeting_id}")
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(_CHUNK_SIZE):
                buf.extend(chunk)
                if len(buf) > _MAX_METADATA_BYTES:
                    raise IngestionError("FETCH_FAILED", f"BBB metadata.xml too large for {ref.meeting_id}")
        finally:
            resp.release()

        return parse_bbb_metadata_xml(
            ref.meeting_id,
            bytes(buf),
            max_duration_sec=self.max_duration_sec,
        )

    async def _probe_stream(
        self,
        session: aiohttp.ClientSession,
        stream_url: str,
        proxy_url: str,
        *,
        candidate_path: str = "",
    ) -> str:
        """HEAD-probes a BBB media URL. Returns 'ok', 'missing', or 'skip_probe'."""
        max_bytes = self.max_filesize_mb * 1024 * 1024
        label = candidate_path or redact_url_for_log(stream_url)
        resp, _final = await self._request_with_safe_redirects(
            session, stream_url, proxy_url, method="HEAD"
        )
        try:
            content_type = _norm_content_type(resp.headers.get("Content-Type"))
            cl_raw = resp.headers.get("Content-Length")
            cl_val = _parse_content_length(cl_raw)
            if resp.status in (401, 403):
                logger.warning(
                    "BBB candidate rejected candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
                raise IngestionError("LMS_AUTH_REQUIRED", f"BBB stream HTTP {resp.status}")
            if resp.status in (404, 410):
                logger.warning(
                    "BBB candidate rejected candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
                return "missing"
            if resp.status in (405, 501):
                logger.warning(
                    "BBB candidate probe unsupported candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
                return "skip_probe"
            if resp.status != 200:
                logger.warning(
                    "BBB candidate rejected candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
                return "missing"
            if cl_val is not None and cl_val > max_bytes:
                logger.warning(
                    "BBB candidate too large candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_val,
                )
                raise IngestionError(
                    "TOO_LARGE_URL",
                    f"BBB stream Content-Length {cl_val} exceeds {self.max_filesize_mb} MB limit",
                )
            if content_type not in _ACCEPTED_CONTENT_TYPES:
                # Some BBB nginx servers mislabel valid WebM/MP4 files (e.g. text/html);
                # verify via actual media magic bytes during GET instead of rejecting blindly.
                logger.warning(
                    "BBB candidate unexpected content_type (will verify magic bytes) "
                    "candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
            return "ok"
        finally:
            resp.release()

    async def _download_stream(
        self,
        session: aiohttp.ClientSession,
        stream_url: str,
        ext: str,
        proxy_url: str,
        job_dir: Path,
        *,
        candidate_path: str = "",
    ) -> Path | None:
        """Streams a BBB media candidate. Returns None on 404/410 so caller can fall back."""
        max_bytes = self.max_filesize_mb * 1024 * 1024
        label = candidate_path or redact_url_for_log(stream_url)
        resp, _final_url = await self._request_with_safe_redirects(
            session, stream_url, proxy_url, method="GET"
        )
        dest: Path | None = None
        try:
            content_type = _norm_content_type(resp.headers.get("Content-Type"))
            cl_raw = resp.headers.get("Content-Length")
            cl_val = _parse_content_length(cl_raw)
            if resp.status in (401, 403):
                logger.warning(
                    "BBB candidate rejected candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
                raise IngestionError("LMS_AUTH_REQUIRED", f"BBB stream HTTP {resp.status}")
            if resp.status in (404, 410):
                logger.warning(
                    "BBB candidate rejected candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
                return None
            if resp.status != 200:
                logger.warning(
                    "BBB candidate rejected candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
                raise IngestionError("FETCH_FAILED", f"BBB stream HTTP {resp.status}", retryable=resp.status >= 500)
            if cl_val is not None and cl_val > max_bytes:
                logger.warning(
                    "BBB candidate too large candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_val,
                )
                raise IngestionError(
                    "TOO_LARGE_URL",
                    f"BBB stream Content-Length {cl_val} exceeds {self.max_filesize_mb} MB limit",
                )
            if content_type not in _ACCEPTED_CONTENT_TYPES:
                logger.warning(
                    "BBB candidate unexpected content_type on GET (verifying magic bytes) "
                    "candidate=%s status=%s content_type=%r content_length=%s",
                    label,
                    resp.status,
                    content_type,
                    cl_raw or "-",
                )
            dest = job_dir / f"source{ext}"
            total = 0
            magic_checked = False
            head = bytearray()
            with dest.open("wb") as fh:
                async for chunk in resp.content.iter_chunked(_CHUNK_SIZE):
                    total += len(chunk)
                    if total > max_bytes:
                        raise IngestionError(
                            "TOO_LARGE_URL",
                            f"BBB stream exceeded {self.max_filesize_mb} MB during download",
                        )
                    if not magic_checked:
                        head.extend(chunk[: max(0, 32 - len(head))])
                        if len(head) >= 32:
                            if sniff_media_type(bytes(head)) is None:
                                logger.warning(
                                    "BBB candidate rejected by magic bytes "
                                    "candidate=%s status=%s content_type=%r content_length=%s",
                                    label,
                                    resp.status,
                                    content_type,
                                    cl_raw or "-",
                                )
                                raise IngestionError(
                                    "FETCH_FAILED",
                                    f"BBB stream failed magic-byte validation (content_type={content_type or 'none'})",
                                )
                            magic_checked = True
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
            logger.warning(
                "BBB candidate rejected by magic bytes "
                "candidate=%s status=%s content_type=%r content_length=%s",
                label,
                resp.status,
                content_type,
                cl_raw or "-",
            )
            raise IngestionError(
                "FETCH_FAILED",
                f"BBB stream failed magic-byte validation: {exc.message}",
            ) from exc
        return dest

    async def resolve_and_download(
        self,
        url: str,
        ref: BBBRecordingRef,
        job_dir: Path,
        *,
        on_progress: Callable[[float, str], Awaitable[None]] | None = None,
    ) -> ResolvedMedia:
        safe_page_url = redact_url_for_log(url)
        job_dir.mkdir(parents=True, exist_ok=True)

        async with EgressGuardProxy(
            outbound_proxy_url=self.outbound_proxy_url,
            outbound_proxy_domains=self.outbound_proxy_domains,
            allow_vpn_fake_ip=self.allow_vpn_fake_ip,
        ) as guard:
            meta_timeout = aiohttp.ClientTimeout(total=self.preflight_timeout_sec, connect=15)
            async with aiohttp.ClientSession(
                timeout=meta_timeout,
                trust_env=False,
                headers={"User-Agent": _USER_AGENT},
            ) as meta_session:
                meta = await self._fetch_metadata(meta_session, ref, guard.url)

            if on_progress is not None:
                await on_progress(20.0, "fetching")

            dl_timeout = aiohttp.ClientTimeout(total=self.download_timeout_sec, connect=15)
            last_err: IngestionError | None = None

            async with aiohttp.ClientSession(
                timeout=dl_timeout,
                trust_env=False,
                headers={"User-Agent": _USER_AGENT},
            ) as dl_session:
                for rel_path, ext in _STREAM_CANDIDATES:
                    stream_url = f"{ref.origin}/presentation/{ref.meeting_id}/{rel_path}"
                    safe_stream_url = redact_url_for_log(stream_url)
                    try:
                        probe = await self._probe_stream(
                            dl_session, stream_url, guard.url, candidate_path=rel_path
                        )
                        if probe == "missing":
                            continue
                        media_path = await self._download_stream(
                            dl_session,
                            stream_url,
                            ext,
                            guard.url,
                            job_dir,
                            candidate_path=rel_path,
                        )
                        if media_path is None:
                            continue
                        logger.info(
                            "BBB resolved meeting=%s stream=%s dur=%s bytes=%d",
                            ref.meeting_id,
                            rel_path,
                            meta.duration_sec,
                            media_path.stat().st_size,
                        )
                        return ResolvedMedia(
                            local_path=media_path,
                            title=meta.title,
                            duration_sec=meta.duration_sec,
                            source_domain=ref.source_domain,
                            is_public_url=True,
                        )
                    except IngestionError as exc:
                        last_err = exc
                        logger.warning(
                            "BBB stream failed meeting=%s stream=%s code=%s url=%s detail=%s",
                            ref.meeting_id,
                            rel_path,
                            exc.code,
                            safe_stream_url,
                            sanitize_log_detail(exc.message),
                        )
                        if exc.code in {
                            "SSRF_BLOCKED",
                            "TOO_LARGE_URL",
                            "TOO_LONG",
                            "LMS_AUTH_REQUIRED",
                        }:
                            raise
                    except (TimeoutError, aiohttp.ClientError, OSError) as exc:
                        last_err = IngestionError(
                            "FETCH_FAILED",
                            f"BBB stream I/O error: {type(exc).__name__}",
                            retryable=True,
                        )
                        logger.warning(
                            "BBB stream I/O error meeting=%s stream=%s url=%s err=%s",
                            ref.meeting_id,
                            rel_path,
                            safe_stream_url,
                            sanitize_log_detail(f"{type(exc).__name__}: {exc}"),
                        )

            logger.warning(
                "BBB no playable streams meeting=%s url=%s",
                ref.meeting_id,
                safe_page_url,
            )
            raise last_err or IngestionError(
                "FETCH_FAILED",
                f"No playable BBB stream found for {ref.meeting_id}",
                retryable=False,
            )
