"""Safe, summary-first token budgeting for Flashcards, Quiz, and Cheat Sheet generation."""

from __future__ import annotations

import json
from typing import Any

from lectra.asr.base import TranscriptResult, TranscriptSegment
from lectra.llm.chunker import estimate_tokens


def _trim_to_tokens(text: str, max_tokens: int) -> str:
    stripped = (text or "").strip()
    if estimate_tokens(stripped) <= max_tokens:
        return stripped
    # Binary-search safe prefix length respecting Persian-aware estimate_tokens
    lo, hi = 0, len(stripped)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = stripped[:mid].rstrip()
        if estimate_tokens(cand) <= max_tokens:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    # Snap back to last whitespace boundary if possible
    sp = best.rfind(" ")
    if sp > len(best) // 2:
        best = best[:sp].rstrip()
    return best


def _row_to_full_transcript(t_row: dict[str, Any]) -> TranscriptResult:
    raw_segs = json.loads(t_row.get("segments_json") or "[]")
    segments = [
        TranscriptSegment(
            id=int(s.get("id", idx)),
            paragraph_id=int(s.get("paragraph_id", 0)),
            start_sec=float(s.get("start_sec", 0.0)),
            end_sec=float(s.get("end_sec", 0.0)),
            lang=str(s.get("lang") or t_row.get("detected_lang") or "fa"),
            text=str(s.get("text") or ""),
            words=[],
        )
        for idx, s in enumerate(raw_segs)
        if isinstance(s, dict)
    ]
    return TranscriptResult(
        text=str(t_row.get("plain_text") or ""),
        segments=segments,
        detected_lang=str(t_row.get("detected_lang") or "fa"),
        lang_confidence=float(t_row.get("lang_confidence") or 1.0),
        duration_sec=float(t_row.get("duration_sec") or 0.0),
        word_count=int(t_row.get("word_count") or 0),
        asr_backend=str(t_row.get("asr_backend") or "cached"),
        asr_model=str(t_row.get("asr_model") or "cached"),
        processing_ms=int(t_row.get("processing_ms") or 0),
    )


def build_study_source_transcript(
    t_row: dict[str, Any],
    *,
    key_points: dict[str, Any] | None = None,
    exam_points: dict[str, Any] | None = None,
    max_tokens: int = 1800,
) -> TranscriptResult:
    """Returns compact summary-first TranscriptResult safely within tight-TPM budgets."""
    full_tr = _row_to_full_transcript(t_row)
    if estimate_tokens(full_tr.text) <= max_tokens:
        return full_tr

    parts: list[str] = []
    if isinstance(key_points, dict):
        title = str(key_points.get("title_fa") or "").strip()
        if title:
            parts.append(f"عنوان جلسه: {title}")
        exec_sum = str(key_points.get("executive_summary_fa") or "").strip()
        if exec_sum:
            parts.append(f"خلاصه اجرایی: {exec_sum}")
        for sec in key_points.get("sections") or []:
            if not isinstance(sec, dict):
                continue
            h = str(sec.get("heading") or "").strip()
            ts = str(sec.get("timestamp") or "").strip()
            bullets = "؛ ".join(
                str(b).strip() for b in (sec.get("bullets") or [])[:5] if str(b).strip()
            )
            if h or bullets:
                prefix = f"[{ts}] " if ts else ""
                parts.append(f"{prefix}{h}: {bullets}")
        terms = key_points.get("technical_terms") or []
        term_lines = [
            f"{t.get('fa', '')} ({t.get('term', '')})"
            for t in terms[:12]
            if isinstance(t, dict) and (t.get("fa") or t.get("term"))
        ]
        if term_lines:
            parts.append("اصطلاحات مهم: " + "، ".join(term_lines))

    if isinstance(exam_points, dict):
        topics = [str(x).strip() for x in (exam_points.get("high_yield_topics") or []) if str(x).strip()]
        if topics:
            parts.append("مباحث پرتکرار: " + "، ".join(topics[:8]))
        formulas = [str(x).strip() for x in (exam_points.get("formulas_or_definitions") or []) if str(x).strip()]
        if formulas:
            parts.append("فرمول‌ها و تعاریف: " + "؛ ".join(formulas[:8]))

    if parts:
        compact_text = _trim_to_tokens("\n".join(parts), max_tokens)
    else:
        # No summary cached yet: sample evenly from start/middle/end within max_tokens.
        raw_segs = [s.text.strip() for s in full_tr.segments if s.text.strip()]
        if len(raw_segs) >= 6:
            step = max(1, len(raw_segs) // 18)
            sampled = "\n".join(raw_segs[::step])
            compact_text = _trim_to_tokens(sampled, max_tokens)
        else:
            compact_text = _trim_to_tokens(full_tr.text, max_tokens)

    return TranscriptResult(
        text=compact_text,
        segments=[
            TranscriptSegment(
                id=0,
                paragraph_id=0,
                start_sec=0.0,
                end_sec=full_tr.duration_sec,
                lang=full_tr.detected_lang,
                text=compact_text,
                words=[],
            )
        ],
        detected_lang=full_tr.detected_lang,
        lang_confidence=full_tr.lang_confidence,
        duration_sec=full_tr.duration_sec,
        word_count=len(compact_text.split()),
        asr_backend=full_tr.asr_backend,
        asr_model=full_tr.asr_model,
        processing_ms=full_tr.processing_ms,
    )
