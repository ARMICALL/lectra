"""Hardened audio-only yt-dlp resolver routed strictly through EgressGuardProxy."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlparse

from lectra.asr.base import TranscriptResult, TranscriptSegment
from lectra.ingestion.aparat_resolver import AparatApiResolver, extract_aparat_uid
from lectra.ingestion.bbb_resolver import BBBPlaybackResolver, extract_bbb_ref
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

_SUB_PREFERRED_LANGS: tuple[str, ...] = ("fa", "fa-IR", "fa-Arab", "en", "en-US", "en-GB")
_VTT_CUE_RE = re.compile(
    r"^\s*((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})"
)
_VTT_TAG_RE = re.compile(r"<[^>]+>")


def _parse_cue_seconds(stamp: str) -> float:
    norm = stamp.strip().replace(",", ".")
    parts = norm.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    return int(parts[0]) * 60 + float(parts[1])


def pick_preferred_subtitle_lang(info: dict) -> str | None:
    """Picks the best available Persian or English subtitle language key from yt-dlp metadata."""
    for bucket_name in ("subtitles", "automatic_captions"):
        bucket = info.get(bucket_name)
        if not isinstance(bucket, dict) or not bucket:
            continue
        lower_map = {str(k).lower(): str(k) for k, v in bucket.items() if v}
        for pref in _SUB_PREFERRED_LANGS:
            hit = lower_map.get(pref.lower())
            if hit:
                return hit
        for k_low, orig in lower_map.items():
            if k_low.startswith(("fa-", "fa_")):
                return orig
        for k_low, orig in lower_map.items():
            if k_low.startswith(("en-", "en_")):
                return orig
    return None


def parse_vtt_to_transcript(
    raw_text: str,
    lang: str,
    *,
    duration_hint: float | None = None,
) -> TranscriptResult | None:
    """Parses VTT/SRT subtitle text into a deduplicated TranscriptResult (None if too sparse)."""
    if not raw_text or not raw_text.strip():
        return None
    norm_lang = "fa" if lang.lower().startswith("fa") else "en" if lang.lower().startswith("en") else lang.lower()
    segments: list[TranscriptSegment] = []
    last_line = ""
    lines = raw_text.replace("\r\n", "\n").splitlines()
    idx = 0
    while idx < len(lines):
        m = _VTT_CUE_RE.match(lines[idx])
        if not m:
            idx += 1
            continue
        start_sec = _parse_cue_seconds(m.group(1))
        end_sec = _parse_cue_seconds(m.group(2))
        idx += 1
        cue_parts: list[str] = []
        while idx < len(lines) and lines[idx].strip():
            cleaned = html.unescape(_VTT_TAG_RE.sub("", lines[idx])).strip()
            cleaned = " ".join(cleaned.split())
            if cleaned and cleaned != last_line:
                cue_parts.append(cleaned)
                last_line = cleaned
            idx += 1
        text = " ".join(cue_parts).strip()
        if text:
            segments.append(
                TranscriptSegment(
                    id=len(segments),
                    paragraph_id=len(segments),
                    start_sec=start_sec,
                    end_sec=max(end_sec, start_sec),
                    lang=norm_lang,
                    text=text,
                    words=[],
                )
            )
    full_text = " ".join(s.text for s in segments).strip()
    word_count = len(full_text.split())
    if word_count < 2:
        return None
    dur = float(duration_hint) if duration_hint else (segments[-1].end_sec if segments else 0.0)
    return TranscriptResult(
        text=full_text,
        segments=segments,
        detected_lang=norm_lang,
        lang_confidence=0.95,
        duration_sec=dur,
        word_count=word_count,
        asr_backend="ytdlp-subs",
        asr_model=f"subtitle:{norm_lang}",
        processing_ms=0,
    )


def classify_ytdlp_error(url: str, stderr_text: str) -> IngestionError:
    """Maps raw yt-dlp stderr to safe typed error codes without leaking URL query secrets."""
    safe_url = redact_url_for_log(url)
    host = (urlparse(url).hostname or "").lower()
    low = (stderr_text or "").lower().replace("\u2019", "'")

    if "blocked by lectra egress policy" in low or "ssrf" in low:
        return IngestionError("SSRF_BLOCKED", f"Blocked target URL: {safe_url}")
    if "does not pass filter" in low and "is_live" in low:
        return IngestionError("LIVE_STREAM_UNSUPPORTED", f"Live stream rejected: {safe_url}")
    if "duration <=" in low or ("does not pass filter" in low and "duration" in low):
        return IngestionError("TOO_LONG", f"Media exceeds max duration: {safe_url}")
    if "larger than max-filesize" in low or "file is larger than" in low:
        return IngestionError("TOO_LARGE_URL", f"Media exceeds max file size: {safe_url}")
    if "aparat.com" in host and any(
        tok in low for tok in ("unable to extract", "aparat", "regex", "jsondecodeerror")
    ):
        return IngestionError("APARAT_EXTRACTOR_BROKEN", f"Aparat extraction failed: {safe_url}", retryable=False)
    if any(
        tok in low
        for tok in (
            "http error 401",
            "http error 403",
            "unauthorized",
            "forbidden",
            "sign in",
            "log in",
            "login",
            "cookies",
            "private video",
            "text/html",
            "unsupported url",
            "adobe connect",
        )
    ):
        return IngestionError("LMS_AUTH_REQUIRED", f"Authentication or unsupported portal: {safe_url}")
    return IngestionError("FETCH_FAILED", f"Failed to resolve media from {safe_url}", retryable=True)


def _kill_proc(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


class YtDlpResolver:
    """Pre-flight metadata inspection + hardened audio-only yt-dlp extraction."""

    def __init__(
        self,
        *,
        max_duration_sec: int = 9000,
        max_filesize_mb: int = 200,
        outbound_proxy_url: str = "",
        outbound_proxy_domains: tuple[str, ...] = (),
        allow_vpn_fake_ip: bool = False,
        concurrent_fragments: int = 6,
        preflight_timeout_sec: float = 45.0,
        download_timeout_sec: float = 600.0,
    ) -> None:
        self.max_duration_sec = max_duration_sec
        self.max_filesize_mb = max_filesize_mb
        self.outbound_proxy_url = outbound_proxy_url
        self.outbound_proxy_domains = outbound_proxy_domains
        self.allow_vpn_fake_ip = allow_vpn_fake_ip
        self.concurrent_fragments = max(1, min(16, concurrent_fragments))
        self.preflight_timeout_sec = preflight_timeout_sec
        self.download_timeout_sec = download_timeout_sec
        self._aparat = AparatApiResolver(
            max_duration_sec=max_duration_sec,
            max_filesize_mb=max_filesize_mb,
            outbound_proxy_url=outbound_proxy_url,
            outbound_proxy_domains=outbound_proxy_domains,
            allow_vpn_fake_ip=allow_vpn_fake_ip,
            preflight_timeout_sec=preflight_timeout_sec,
            download_timeout_sec=download_timeout_sec,
        )
        self._bbb = BBBPlaybackResolver(
            max_duration_sec=max_duration_sec,
            max_filesize_mb=max_filesize_mb,
            outbound_proxy_url=outbound_proxy_url,
            outbound_proxy_domains=outbound_proxy_domains,
            allow_vpn_fake_ip=allow_vpn_fake_ip,
            preflight_timeout_sec=preflight_timeout_sec,
            download_timeout_sec=download_timeout_sec,
        )

    def _base_args(self, proxy_url: str) -> list[str]:
        return [
            sys.executable,
            "-m",
            "yt_dlp",
            "--no-config",
            "--no-exec",
            "--no-playlist",
            "--restrict-filenames",
            "--no-warnings",
            "--socket-timeout",
            "15",
            "--retries",
            "2",
            "--concurrent-fragments",
            str(self.concurrent_fragments),
            "--proxy",
            proxy_url,
        ]

    async def _run(self, cmd: list[str], timeout_sec: float) -> tuple[int, bytes, bytes]:
        kwargs: dict = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            return int(proc.returncode or 0), stdout, stderr
        except (TimeoutError, asyncio.CancelledError) as exc:
            _kill_proc(proc)
            await proc.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise IngestionError("FETCH_TIMEOUT", "Media resolution timed out", retryable=True) from exc

    async def _download_hls_with_ytdlp(self, hls_url: str, proxy_url: str, job_dir: Path) -> Path:
        out_tmpl = str(job_dir / "source.%(ext)s")
        dl_cmd = [
            *self._base_args(proxy_url),
            "--max-downloads",
            "1",
            "--max-filesize",
            f"{self.max_filesize_mb}M",
            "--match-filter",
            f"!is_live & duration <= {self.max_duration_sec}",
            "-f",
            "bestaudio/best",
            "-o",
            out_tmpl,
            hls_url,
        ]
        rc, _out, err = await self._run(dl_cmd, self.download_timeout_sec)
        err_text = err.decode("utf-8", errors="replace")
        if rc != 0:
            classified = classify_ytdlp_error(hls_url, err_text)
            logger.warning(
                "yt-dlp HLS download failed code=%s rc=%d url=%s stderr=%s",
                classified.code,
                rc,
                redact_url_for_log(hls_url),
                sanitize_log_detail(err_text),
            )
            raise classified
        return self._select_downloaded_file(job_dir)

    def _select_downloaded_file(self, job_dir: Path) -> Path:
        candidates = [
            p
            for p in job_dir.iterdir()
            if p.is_file() and p.name.startswith("source.") and not p.name.endswith(".part")
        ]
        if not candidates:
            raise IngestionError("FETCH_FAILED", "No media file produced by resolver")
        media_path = max(candidates, key=lambda p: p.stat().st_size)
        if media_path.stat().st_size > self.max_filesize_mb * 1024 * 1024:
            media_path.unlink(missing_ok=True)
            raise IngestionError("TOO_LARGE_URL", "Downloaded media exceeds max size")
        try:
            validate_media_magic_bytes(media_path)
        except FileSecurityError as exc:
            media_path.unlink(missing_ok=True)
            raise IngestionError("LMS_AUTH_REQUIRED", "Fetched content is not valid media") from exc
        return media_path

    async def _try_fetch_subtitles(
        self,
        url: str,
        info: dict,
        proxy_url: str,
        job_dir: Path,
        duration_hint: float | None,
    ) -> TranscriptResult | None:
        sub_lang = pick_preferred_subtitle_lang(info)
        if not sub_lang:
            return None
        sub_tmpl = str(job_dir / "subs.%(ext)s")
        sub_cmd = [
            *self._base_args(proxy_url),
            "--skip-download",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs",
            sub_lang,
            "--sub-format",
            "vtt/srt",
            "-o",
            sub_tmpl,
            url,
        ]
        try:
            rc, _out, _err = await self._run(sub_cmd, self.preflight_timeout_sec)
            if rc != 0:
                return None
            sub_files = [
                p
                for p in job_dir.iterdir()
                if p.is_file() and p.name.startswith("subs.") and p.suffix.lower() in {".vtt", ".srt"}
            ]
            if not sub_files:
                return None
            raw = sub_files[0].read_text(encoding="utf-8", errors="replace")
            parsed_tr = parse_vtt_to_transcript(raw, sub_lang, duration_hint=duration_hint)
            if parsed_tr is not None:
                logger.info(
                    "subtitle-first HIT lang=%s words=%d url=%s",
                    parsed_tr.detected_lang,
                    parsed_tr.word_count,
                    redact_url_for_log(url),
                )
            return parsed_tr
        except Exception as exc:  # noqa: BLE001 - graceful fallback to audio download + ASR
            logger.debug("Subtitle-first extraction skipped: %s", exc)
            return None
        finally:
            for p in job_dir.glob("subs.*"):
                p.unlink(missing_ok=True)

    async def resolve_and_download(
        self,
        url: str,
        job_dir: Path,
        on_progress: Callable[[float, str], Awaitable[None]] | None = None,
    ) -> ResolvedMedia:
        try:
            parsed = validate_and_parse_url(url)
        except UrlPolicyError as exc:
            raise IngestionError(exc.code, exc.message) from exc

        # Use dedicated Aparat public JSON API when URL matches Aparat video/embed/mobile variants.
        aparat_uid = extract_aparat_uid(parsed.raw)
        if aparat_uid is not None:
            return await self._aparat.resolve_and_download(
                parsed.raw,
                aparat_uid,
                job_dir,
                on_progress=on_progress,
                hls_downloader=self._download_hls_with_ytdlp,
            )

        # Use dedicated BigBlueButton 2.x playback resolver when URL matches BBB presentation path.
        bbb_ref = extract_bbb_ref(parsed.raw)
        if bbb_ref is not None:
            return await self._bbb.resolve_and_download(
                parsed.raw,
                bbb_ref,
                job_dir,
                on_progress=on_progress,
            )

        job_dir.mkdir(parents=True, exist_ok=True)
        async with EgressGuardProxy(
            outbound_proxy_url=self.outbound_proxy_url,
            outbound_proxy_domains=self.outbound_proxy_domains,
            allow_vpn_fake_ip=self.allow_vpn_fake_ip,
        ) as guard:
            # 1) Pre-flight metadata inspection
            meta_cmd = [
                *self._base_args(guard.url),
                "--dump-single-json",
                "--skip-download",
                "--match-filter",
                f"!is_live & duration <= {self.max_duration_sec}",
                parsed.raw,
            ]
            rc, out, err = await self._run(meta_cmd, self.preflight_timeout_sec)
            err_text = err.decode("utf-8", errors="replace")
            if rc != 0:
                classified = classify_ytdlp_error(parsed.raw, err_text)
                logger.warning(
                    "yt-dlp metadata failed code=%s rc=%d url=%s stderr=%s",
                    classified.code,
                    rc,
                    redact_url_for_log(parsed.raw),
                    sanitize_log_detail(err_text),
                )
                raise classified

            title = sanitize_display_filename("lecture", fallback="lecture")
            duration_sec: float | None = None
            info: dict = {}
            max_bytes = self.max_filesize_mb * 1024 * 1024
            if out.strip():
                try:
                    info = json.loads(out.decode("utf-8", errors="replace"))
                    if info.get("is_live"):
                        raise IngestionError("LIVE_STREAM_UNSUPPORTED", "Live stream rejected")
                    dur = info.get("duration")
                    if dur is not None:
                        duration_sec = float(dur)
                        if duration_sec > self.max_duration_sec:
                            raise IngestionError("TOO_LONG", "Media exceeds max duration")
                    est_size = info.get("filesize") or info.get("filesize_approx")
                    if est_size is not None and int(est_size) > max_bytes:
                        raise IngestionError("TOO_LARGE_URL", "Media exceeds max file size")
                    raw_title = info.get("title")
                    if isinstance(raw_title, str) and raw_title.strip():
                        title = raw_title.strip()[:120]
                except json.JSONDecodeError:
                    info = {}

            # 1b) Subtitle-first fast path: skip audio download & Whisper when valid fa/en subs exist.
            if info:
                sub_tr = await self._try_fetch_subtitles(
                    parsed.raw, info, guard.url, job_dir, duration_sec
                )
                if sub_tr is not None:
                    return ResolvedMedia(
                        local_path=None,
                        title=title,
                        duration_sec=sub_tr.duration_sec or duration_sec,
                        source_domain=parsed.hostname,
                        is_public_url=True,
                        pre_extracted_transcript=sub_tr,
                    )

            if on_progress is not None:
                await on_progress(20.0, "fetching")

            # 2) Audio-only hardened download
            out_tmpl = str(job_dir / "source.%(ext)s")
            dl_cmd = [
                *self._base_args(guard.url),
                "--max-downloads",
                "1",
                "--max-filesize",
                f"{self.max_filesize_mb}M",
                "--match-filter",
                f"!is_live & duration <= {self.max_duration_sec}",
                "-f",
                "bestaudio/best",
                "-o",
                out_tmpl,
                parsed.raw,
            ]
            rc, _out, err = await self._run(dl_cmd, self.download_timeout_sec)
            if rc != 0:
                err_text = err.decode("utf-8", errors="replace")
                classified = classify_ytdlp_error(parsed.raw, err_text)
                logger.warning(
                    "yt-dlp download failed code=%s rc=%d url=%s stderr=%s",
                    classified.code,
                    rc,
                    redact_url_for_log(parsed.raw),
                    sanitize_log_detail(err_text),
                )
                raise classified

        media_path = self._select_downloaded_file(job_dir)

        return ResolvedMedia(
            local_path=media_path,
            title=title,
            duration_sec=duration_sec,
            source_domain=parsed.hostname,
            is_public_url=True,
        )
