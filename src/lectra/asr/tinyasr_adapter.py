"""Async subprocess adapter for the isolated Rust tinyasr-cli sidecar."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from pathlib import Path

from lectra.asr.base import ProgressCallback, TranscriptResult, TranscriptSegment, TranscriptWord

logger = logging.getLogger(__name__)


class TinyASRError(RuntimeError):
    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def parse_tinyasr_json(raw: bytes) -> TranscriptResult:
    """Strictly parses the JSON contract emitted by tinyasr-cli."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TinyASRError("ASR_BAD_JSON", f"Invalid JSON from tinyasr-cli: {exc}") from exc

    if not isinstance(data, dict):
        raise TinyASRError("ASR_BAD_JSON", "Expected top-level JSON object")

    if not data.get("ok"):
        err = data.get("error") or {}
        raise TinyASRError(
            str(err.get("code", "ASR_FAILED")),
            str(err.get("message", "tinyasr-cli failed")),
            bool(err.get("retryable", False)),
        )

    engine = data.get("engine") or {}
    audio = data.get("audio") or {}
    lang = data.get("language") or {}
    stats = data.get("stats") or {}

    segments: list[TranscriptSegment] = []
    for seg in data.get("segments") or []:
        words = [
            TranscriptWord(
                text=str(w["text"]),
                start_sec=float(w["start_sec"]),
                end_sec=float(w["end_sec"]),
            )
            for w in (seg.get("words") or [])
        ]
        segments.append(
            TranscriptSegment(
                id=int(seg["id"]),
                paragraph_id=int(seg.get("paragraph_id", 0)),
                start_sec=float(seg["start_sec"]),
                end_sec=float(seg["end_sec"]),
                lang=str(seg.get("lang", lang.get("detected", "fa"))),
                text=str(seg["text"]),
                words=words,
            )
        )

    return TranscriptResult(
        detected_lang=str(lang.get("detected", "fa")),
        lang_confidence=float(lang["confidence"]) if lang.get("confidence") is not None else None,
        duration_sec=float(audio.get("duration_sec", 0.0)),
        speech_sec=float(audio.get("speech_sec", 0.0)),
        text=str(data.get("text", "")),
        segments=segments,
        word_count=int(stats.get("word_count", 0)),
        processing_ms=int(stats.get("processing_ms", 0)),
        asr_backend=str(engine.get("name", "tinyasr-cli")),
        asr_model=str(engine.get("asr_pack", "en-fa.tzf")),
        peak_rss_mb=float(stats.get("peak_rss_mb", 0.0)),
    )


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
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


class TinyASRAdapter:
    """Runs tinyasr-cli via async subprocess with --output JSON file and stderr JSONL progress."""

    backend_name = "tinyasr-cli"

    def __init__(
        self,
        *,
        bin_path: Path,
        model_dir: Path,
        asr_pack: str = "en-fa.tzf",
        threads: int = 4,
        chunk_sec: int = 30,
        timeout_sec: int = 1800,
    ) -> None:
        self.bin_path = Path(bin_path)
        self.model_dir = Path(model_dir)
        self.model_name = asr_pack
        self.threads = threads
        self.chunk_sec = chunk_sec
        self.timeout_sec = timeout_sec

    async def transcribe(
        self, wav_path: Path, on_progress: ProgressCallback | None = None
    ) -> TranscriptResult:
        out_json = wav_path.with_suffix(".tinyasr.json")
        cmd = [
            str(self.bin_path),
            "--input",
            str(wav_path),
            "--model-dir",
            str(self.model_dir),
            "--asr-pack",
            self.model_name,
            "--lang",
            "auto",
            "--threads",
            str(self.threads),
            "--chunk-sec",
            str(self.chunk_sec),
            "--word-timestamps",
            "true",
            "--progress-jsonl",
            "--output",
            str(out_json),
        ]
        popen_kwargs: dict = {}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **popen_kwargs,
            )

            async def _read_stderr() -> None:
                assert proc.stderr is not None
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    try:
                        evt = json.loads(line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if evt.get("type") == "progress" and on_progress is not None:
                        pct = float(evt.get("pct", 0.0))
                        stage = str(evt.get("stage", "asr"))
                        await on_progress(pct, stage)

            async def _drain_stdout() -> bytes:
                assert proc.stdout is not None
                return await proc.stdout.read(1024 * 1024)

            try:
                stderr_task = asyncio.create_task(_read_stderr())
                stdout_task = asyncio.create_task(_drain_stdout())
                await asyncio.wait_for(proc.wait(), timeout=self.timeout_sec)
                await asyncio.gather(stderr_task, stdout_task)
            except TimeoutError as exc:
                _kill_process_tree(proc)
                await proc.wait()
                raise TinyASRError("ASR_TIMEOUT", "Transcription exceeded timeout", retryable=True) from exc
            except asyncio.CancelledError:
                _kill_process_tree(proc)
                await proc.wait()
                raise

            if out_json.exists() and out_json.stat().st_size > 0:
                return parse_tinyasr_json(out_json.read_bytes())

            raise TinyASRError(
                "ASR_FAILED",
                f"tinyasr-cli exited with code {proc.returncode} without JSON output",
                retryable=proc.returncode in {4, 5},
            )
        finally:
            out_json.unlink(missing_ok=True)
