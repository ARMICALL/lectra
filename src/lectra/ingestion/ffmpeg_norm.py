"""Local-only ffprobe validation and FFmpeg normalization to 16kHz mono PCM16 WAV."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from pathlib import Path

from lectra.ingestion.models import IngestionError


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


class FFmpegNormalizer:
    """Strictly operates on local files (-protocol_whitelist file) — never remote URLs."""

    def __init__(
        self,
        *,
        max_duration_sec: int = 9000,
        max_wav_size_mb: int = 300,
        timeout_sec: float = 300.0,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.max_duration_sec = max_duration_sec
        self.max_wav_size_mb = max_wav_size_mb
        self.timeout_sec = timeout_sec
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin

    async def probe(self, input_path: Path) -> float:
        cmd = [
            self.ffprobe_bin,
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(input_path),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        except TimeoutError as exc:
            _kill_proc(proc)
            await proc.wait()
            raise IngestionError("INVALID_MEDIA", "ffprobe timed out") from exc

        if proc.returncode != 0:
            raise IngestionError("INVALID_MEDIA", "ffprobe rejected media file")
        try:
            info = json.loads(stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise IngestionError("INVALID_MEDIA", "Invalid ffprobe output") from exc

        streams = info.get("streams") or []
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        if not has_audio:
            raise IngestionError("INVALID_MEDIA", "File contains no audio stream")

        raw_dur = (info.get("format") or {}).get("duration")
        duration = float(raw_dur) if raw_dur is not None else 0.0
        if duration > self.max_duration_sec:
            raise IngestionError("TOO_LONG", f"Audio duration {duration:.1f}s exceeds limit")
        return duration

    async def normalize_to_wav(self, input_path: Path, wav_path: Path) -> float:
        duration = await self.probe(input_path)
        max_bytes = self.max_wav_size_mb * 1024 * 1024
        cmd = [
            self.ffmpeg_bin,
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-threads",
            "0",
            "-i",
            str(input_path),
            "-vn",
            "-map",
            "0:a:0",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            "-fs",
            str(max_bytes),
            str(wav_path),
        ]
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
            _, _ = await asyncio.wait_for(proc.communicate(), timeout=self.timeout_sec)
        except (TimeoutError, asyncio.CancelledError) as exc:
            _kill_proc(proc)
            await proc.wait()
            wav_path.unlink(missing_ok=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise IngestionError("NORMALIZE_TIMEOUT", "FFmpeg timed out", retryable=True) from exc

        if proc.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 44:
            wav_path.unlink(missing_ok=True)
            raise IngestionError("INVALID_MEDIA", "FFmpeg failed to normalize audio")
        return duration
