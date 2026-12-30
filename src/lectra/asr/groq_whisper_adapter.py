"""Groq Whisper cloud STT adapter (whisper-large-v3-turbo) with compression, chunking, and fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import shutil
import signal
import tempfile
import time
from pathlib import Path

import httpx

from lectra.asr.base import ProgressCallback, STTAdapter, TranscriptResult, TranscriptSegment

logger = logging.getLogger(__name__)

GROQ_TRANSCRIPTIONS_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


class GroqASRError(RuntimeError):
    """Raised when Groq Whisper transcription fails (never includes API keys)."""

    def __init__(self, code: str, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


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


class GroqWhisperAdapter:
    """Compresses audio to 16kHz mono Opus (24 kbps), splits >24 MB, and transcribes via Groq."""

    backend_name = "groq-whisper"

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = "whisper-large-v3-turbo",
        bitrate: str = "24k",
        max_upload_mb: int = 24,
        chunk_concurrency: int = 2,
        timeout_sec: float = 180.0,
        proxy_url: str = "",
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        max_retries: int = 1,
    ) -> None:
        self.api_key = api_key.strip()
        self.model_name = model_name
        self.bitrate = bitrate
        self.max_upload_bytes = max(1, max_upload_mb) * 1024 * 1024
        self.chunk_concurrency = max(1, min(4, chunk_concurrency))
        self.timeout_sec = timeout_sec
        self.proxy_url = proxy_url.strip()
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.max_retries = max_retries

    async def _run_proc(self, cmd: list[str], timeout_sec: float = 300.0) -> tuple[int, bytes]:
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
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            return int(proc.returncode or 0), stdout
        except (TimeoutError, asyncio.CancelledError) as exc:
            _kill_proc(proc)
            await proc.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise GroqASRError("ASR_TIMEOUT", "FFmpeg compression/splitting timed out") from exc

    async def _probe_duration(self, path: Path) -> float:
        rc, stdout = await self._run_proc(
            [
                self.ffprobe_bin,
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            timeout_sec=30.0,
        )
        if rc != 0:
            return 0.0
        try:
            info = json.loads(stdout.decode("utf-8", errors="replace"))
            return max(0.0, float((info.get("format") or {}).get("duration") or 0.0))
        except (ValueError, json.JSONDecodeError):
            return 0.0

    async def encode_for_groq(self, input_path: Path, out_path: Path) -> Path:
        """Encodes local audio to lightweight mono 16kHz Opus/OGG (24 kbps default)."""
        rc, _ = await self._run_proc(
            [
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
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "libopus",
                "-b:a",
                self.bitrate,
                str(out_path),
            ],
            timeout_sec=300.0,
        )
        if rc != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            raise GroqASRError("ENCODE_FAILED", "Failed to compress audio for Groq Whisper")
        return out_path

    async def split_audio_chunks(
        self, compressed_path: Path, chunk_dir: Path
    ) -> list[tuple[Path, float]]:
        """Splits audio into sequential <=~22 MB chunks and returns (path, start_offset_sec)."""
        size = compressed_path.stat().st_size
        if size <= self.max_upload_bytes:
            return [(compressed_path, 0.0)]

        total_dur = await self._probe_duration(compressed_path)
        target_bytes = int(self.max_upload_bytes * 0.85)
        num_parts = max(2, (size + target_bytes - 1) // target_bytes)
        seg_sec = max(60, int(total_dur / num_parts)) if total_dur > 0 else 1800

        chunk_dir.mkdir(parents=True, exist_ok=True)
        pattern = str(chunk_dir / "part_%03d.ogg")
        rc, _ = await self._run_proc(
            [
                self.ffmpeg_bin,
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-i",
                str(compressed_path),
                "-f",
                "segment",
                "-segment_time",
                str(seg_sec),
                "-c",
                "copy",
                "-reset_timestamps",
                "1",
                pattern,
            ],
            timeout_sec=300.0,
        )
        parts = sorted(chunk_dir.glob("part_*.ogg"))
        if rc != 0 or not parts:
            raise GroqASRError("SPLIT_FAILED", "Failed to split oversized audio for Groq Whisper")

        result: list[tuple[Path, float]] = []
        offset = 0.0
        for p in parts:
            result.append((p, offset))
            dur = await self._probe_duration(p)
            offset += dur if dur > 0 else float(seg_sec)
        return result

    async def _transcribe_single_chunk(
        self,
        chunk_path: Path,
        offset_sec: float,
        client: httpx.AsyncClient,
    ) -> tuple[str, list[TranscriptSegment], str, float]:
        if not self.api_key:
            raise GroqASRError("GROQ_NO_KEY", "GROQ_API_KEY is not configured")
        headers = {"Authorization": f"Bearer {self.api_key}"}
        data = {
            "model": self.model_name,
            "response_format": "verbose_json",
            "timestamp_granularities[]": "segment",
        }
        audio_bytes = chunk_path.read_bytes()
        last_err: GroqASRError | None = None

        for attempt in range(self.max_retries + 1):
            try:
                resp = await client.post(
                    GROQ_TRANSCRIPTIONS_URL,
                    headers=headers,
                    data=data,
                    files={"file": (chunk_path.name, audio_bytes, "audio/ogg")},
                )
            except httpx.HTTPError as exc:
                last_err = GroqASRError(
                    "GROQ_NETWORK_ERROR", f"Groq Whisper network error: {type(exc).__name__}"
                )
                if attempt < self.max_retries:
                    await asyncio.sleep(0.5 + random.uniform(0.0, 0.4))
                    continue
                raise last_err from exc

            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = GroqASRError(
                    "GROQ_HTTP_RETRYABLE",
                    f"Groq Whisper returned HTTP {resp.status_code}",
                    status_code=resp.status_code,
                )
                if attempt < self.max_retries:
                    await asyncio.sleep(0.8 + random.uniform(0.0, 0.5))
                    continue
                raise last_err

            if resp.status_code >= 400:
                raise GroqASRError(
                    "GROQ_HTTP_ERROR",
                    f"Groq Whisper rejected request (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise GroqASRError("GROQ_BAD_JSON", "Invalid JSON from Groq Whisper") from exc

            lang = str(payload.get("language") or "fa").strip().lower()[:8]
            chunk_dur = float(payload.get("duration") or 0.0)
            chunk_text = str(payload.get("text") or "").strip()
            raw_segs = payload.get("segments") or []
            segs: list[TranscriptSegment] = []
            for idx, s in enumerate(raw_segs):
                if not isinstance(s, dict):
                    continue
                st_txt = str(s.get("text") or "").strip()
                if not st_txt:
                    continue
                segs.append(
                    TranscriptSegment(
                        id=idx,
                        paragraph_id=idx,
                        start_sec=round(float(s.get("start") or 0.0) + offset_sec, 3),
                        end_sec=round(float(s.get("end") or 0.0) + offset_sec, 3),
                        lang=lang,
                        text=st_txt,
                        words=[],
                    )
                )
            if not segs and chunk_text:
                segs.append(
                    TranscriptSegment(
                        id=0,
                        paragraph_id=0,
                        start_sec=round(offset_sec, 3),
                        end_sec=round(offset_sec + chunk_dur, 3),
                        lang=lang,
                        text=chunk_text,
                        words=[],
                    )
                )
            return chunk_text, segs, lang, chunk_dur

        assert last_err is not None
        raise last_err

    async def transcribe(
        self, wav_path: Path, on_progress: ProgressCallback | None = None
    ) -> TranscriptResult:
        t0 = time.monotonic()
        work_dir = Path(tempfile.mkdtemp(prefix="lectra_groq_"))
        try:
            compressed = await self.encode_for_groq(wav_path, work_dir / "audio.ogg")
            chunks = await self.split_audio_chunks(compressed, work_dir / "chunks")
            total_chunks = len(chunks)
            sem = asyncio.Semaphore(self.chunk_concurrency)
            client_kwargs: dict = {"timeout": self.timeout_sec}
            if self.proxy_url:
                client_kwargs["proxy"] = self.proxy_url

            completed = 0
            async with httpx.AsyncClient(**client_kwargs) as client:

                async def _run_chunk(idx: int, c_path: Path, offset_sec: float):
                    nonlocal completed
                    async with sem:
                        res = await self._transcribe_single_chunk(c_path, offset_sec, client)
                    completed += 1
                    if on_progress is not None:
                        await on_progress(completed / total_chunks * 100.0, "asr")
                    return idx, res

                raw_results = await asyncio.gather(
                    *[_run_chunk(i, p, off) for i, (p, off) in enumerate(chunks)]
                )

            raw_results.sort(key=lambda item: item[0])
            texts: list[str] = []
            all_segments: list[TranscriptSegment] = []
            detected_lang = "fa"
            total_dur = 0.0
            seg_id = 0
            for idx, (c_text, c_segs, c_lang, c_dur) in raw_results:
                if idx == 0 and c_lang:
                    detected_lang = c_lang
                if c_text:
                    texts.append(c_text)
                total_dur += c_dur
                for seg in c_segs:
                    all_segments.append(
                        seg.model_copy(update={"id": seg_id, "paragraph_id": seg_id})
                    )
                    seg_id += 1

            full_text = " ".join(texts).strip()
            if total_dur <= 0.0 and all_segments:
                total_dur = all_segments[-1].end_sec
            processing_ms = int((time.monotonic() - t0) * 1000)
            return TranscriptResult(
                detected_lang=detected_lang,
                lang_confidence=1.0,
                duration_sec=total_dur,
                speech_sec=total_dur,
                text=full_text,
                segments=all_segments,
                word_count=len(full_text.split()),
                processing_ms=processing_ms,
                asr_backend=self.backend_name,
                asr_model=self.model_name,
            )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


class AutoFallbackSTTAdapter:
    """Tries Groq Whisper first, falling back transparently to local tinyasr-cli on failure."""

    def __init__(self, primary: GroqWhisperAdapter, fallback: STTAdapter) -> None:
        self.primary = primary
        self.fallback = fallback
        self.backend_name = primary.backend_name
        self.model_name = primary.model_name

    async def transcribe(
        self, wav_path: Path, on_progress: ProgressCallback | None = None
    ) -> TranscriptResult:
        try:
            return await self.primary.transcribe(wav_path, on_progress=on_progress)
        except GroqASRError as exc:
            logger.warning(
                "Groq Whisper failed (%s, status=%s); falling back to local %s",
                exc.code,
                exc.status_code,
                self.fallback.backend_name,
            )
            return await self.fallback.transcribe(wav_path, on_progress=on_progress)
