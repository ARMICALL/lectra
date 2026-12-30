"""Ingestion data models and typed errors."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lectra.asr.base import TranscriptResult


class IngestionError(RuntimeError):
    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class ResolvedMedia:
    local_path: Path | None
    title: str
    duration_sec: float | None
    source_domain: str
    is_public_url: bool
    pre_extracted_transcript: TranscriptResult | None = None
