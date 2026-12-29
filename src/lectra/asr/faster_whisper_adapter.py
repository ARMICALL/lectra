"""Drop-in faster-whisper fallback adapter enabled via ASR_BACKEND=faster_whisper."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from lectra.asr.base import ProgressCallback, TranscriptResult, TranscriptSegment, TranscriptWord


class FasterWhisperAdapter:
    backend_name = "faster-whisper"

    def __init__(self, model_size: str = "small", threads: int = 4) -> None:
        self.model_name = model_size
        self.threads = threads
        self._model = None

    def _load_model(self):
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise RuntimeError(
                    "faster-whisper is not installed; install with `pip install lectra[whisper]`"
                ) from exc
            self._model = WhisperModel(
                self.model_name,
                device="cpu",
                compute_type="int8",
                cpu_threads=self.threads,
            )
        return self._model

    def _run_sync(self, wav_path: Path) -> TranscriptResult:
        t0 = time.monotonic()
        model = self._load_model()
        raw_segments, info = model.transcribe(
            str(wav_path),
            vad_filter=True,
            word_timestamps=True,
        )
        segments: list[TranscriptSegment] = []
        full_parts: list[str] = []
        word_count = 0
        for idx, seg in enumerate(raw_segments):
            words = [
                TranscriptWord(
                    text=w.word.strip(),
                    start_sec=float(w.start),
                    end_sec=float(w.end),
                )
                for w in (seg.words or [])
                if w.word and w.word.strip()
            ]
            txt = seg.text.strip()
            if not txt:
                continue
            full_parts.append(txt)
            word_count += len(words) if words else len(txt.split())
            segments.append(
                TranscriptSegment(
                    id=idx,
                    paragraph_id=idx // 4,
                    start_sec=float(seg.start),
                    end_sec=float(seg.end),
                    lang=str(info.language or "fa"),
                    text=txt,
                    words=words,
                )
            )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return TranscriptResult(
            detected_lang=str(info.language or "fa"),
            lang_confidence=float(info.language_probability) if info.language_probability is not None else None,
            duration_sec=float(info.duration or 0.0),
            speech_sec=sum(max(0.0, s.end_sec - s.start_sec) for s in segments),
            text="\n\n".join(full_parts),
            segments=segments,
            word_count=word_count,
            processing_ms=elapsed_ms,
            asr_backend=self.backend_name,
            asr_model=self.model_name,
        )

    async def transcribe(
        self, wav_path: Path, on_progress: ProgressCallback | None = None
    ) -> TranscriptResult:
        if on_progress is not None:
            await on_progress(5.0, "asr")
        result = await asyncio.to_thread(self._run_sync, wav_path)
        if on_progress is not None:
            await on_progress(100.0, "asr")
        return result
