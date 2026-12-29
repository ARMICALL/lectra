"""Request/response Pydantic models and row helpers for Lectra Study Hub API."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from lectra.asr.base import TranscriptResult, TranscriptSegment


class ChatTurnInput(BaseModel):
    question: str = Field(default="", max_length=400)
    answer: str = Field(default="", max_length=600)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    history: list[ChatTurnInput] = Field(default_factory=list, max_length=3)


def safe_json_loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def row_to_transcript_result(row: dict[str, Any]) -> TranscriptResult:
    raw_segs = safe_json_loads(row.get("segments_json")) or []
    segments = [
        TranscriptSegment(
            id=int(s.get("id", idx)),
            paragraph_id=int(s.get("paragraph_id", 0)),
            start_sec=float(s.get("start_sec", 0.0)),
            end_sec=float(s.get("end_sec", 0.0)),
            lang=str(s.get("lang") or row.get("detected_lang") or "fa"),
            text=str(s.get("text") or ""),
            words=[],
        )
        for idx, s in enumerate(raw_segs)
        if isinstance(s, dict)
    ]
    return TranscriptResult(
        text=str(row.get("plain_text") or ""),
        segments=segments,
        detected_lang=str(row.get("detected_lang") or "fa"),
        lang_confidence=float(row.get("lang_confidence") or 1.0),
        duration_sec=float(row.get("duration_sec") or 0.0),
        word_count=int(row.get("word_count") or 0),
        asr_backend=str(row.get("asr_backend") or "cached"),
        asr_model=str(row.get("asr_model") or "cached"),
        processing_ms=int(row.get("processing_ms") or 0),
    )


def format_short_date(iso_ts: str | None) -> str:
    if not iso_ts:
        return "—"
    from datetime import datetime

    try:
        return datetime.fromisoformat(iso_ts).strftime("%Y/%m/%d")
    except ValueError:
        return "—"


def clean_snippet(raw: str | None) -> str:
    """Strips internal FTS5 highlight sentinels into plain safe text for JSON clients."""
    if not raw:
        return ""
    return raw.replace("\x01", "").replace("\x02", "").strip()
