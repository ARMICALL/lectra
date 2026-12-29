"""STTAdapter protocol and normalized transcript models."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field


class TranscriptWord(BaseModel):
    text: str
    start_sec: float
    end_sec: float


class TranscriptSegment(BaseModel):
    id: int
    paragraph_id: int = 0
    start_sec: float
    end_sec: float
    lang: str = "fa"
    text: str
    words: list[TranscriptWord] = Field(default_factory=list)


class TranscriptResult(BaseModel):
    detected_lang: str
    lang_confidence: float | None = None
    duration_sec: float
    speech_sec: float = 0.0
    text: str
    segments: list[TranscriptSegment]
    word_count: int
    processing_ms: int
    asr_backend: str
    asr_model: str
    peak_rss_mb: float = 0.0


ProgressCallback = Callable[[float, str], Awaitable[None]]


class STTAdapter(Protocol):
    backend_name: str
    model_name: str

    async def transcribe(
        self, wav_path: Path, on_progress: ProgressCallback | None = None
    ) -> TranscriptResult: ...
