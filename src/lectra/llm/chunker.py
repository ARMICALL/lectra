"""Paragraph- and timestamp-aware token chunker for Map-Reduce LLM processing."""

from __future__ import annotations

import math
from dataclasses import dataclass

from lectra.asr.base import TranscriptSegment


@dataclass(frozen=True)
class TranscriptChunk:
    index: int
    start_sec: float
    end_sec: float
    text: str
    estimated_tokens: int


def format_hhmmss(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def estimate_tokens(text: str) -> int:
    """Persian-aware token estimate (~1.6 chars/token non-ASCII, ~4 chars/token ASCII)."""
    stripped = (text or "").strip()
    if not stripped:
        return 0
    ascii_chars = sum(1 for ch in stripped if ord(ch) < 128)
    non_ascii_chars = len(stripped) - ascii_chars
    return max(1, math.ceil(ascii_chars / 4.0 + non_ascii_chars / 1.6))


def format_segment_line(seg: TranscriptSegment) -> str:
    return f"[{format_hhmmss(seg.start_sec)}] {seg.text.strip()}"


def chunk_segments(
    segments: list[TranscriptSegment],
    target_tokens: int = 4500,
    overlap_tokens: int = 150,
) -> list[TranscriptChunk]:
    """Splits segments into bounded token chunks aligned on segment/paragraph boundaries."""
    if not segments:
        return []
    target = max(50, target_tokens)
    overlap = max(0, min(overlap_tokens, target // 2))

    # Group non-empty segments
    items: list[tuple[TranscriptSegment, str, int]] = []
    for seg in segments:
        txt = seg.text.strip()
        if not txt:
            continue
        tok = estimate_tokens(txt)
        items.append((seg, txt, tok))

    if not items:
        return []

    chunks: list[TranscriptChunk] = []
    i = 0
    while i < len(items):
        start_i = i
        cur_items: list[tuple[TranscriptSegment, str, int]] = []
        cur_tok = 0
        while i < len(items):
            seg, txt, tok = items[i]
            if cur_items and cur_tok + tok > target:
                break
            cur_items.append((seg, txt, tok))
            cur_tok += tok
            i += 1
            if cur_tok >= target:
                break

        joined = "\n\n".join(txt if len(cur_items) == 1 and tok > target else format_segment_line(seg) for seg, txt, tok in cur_items)
        chunks.append(
            TranscriptChunk(
                index=len(chunks),
                start_sec=cur_items[0][0].start_sec,
                end_sec=cur_items[-1][0].end_sec,
                text=joined,
                estimated_tokens=cur_tok,
            )
        )

        if i >= len(items):
            break
        # Step back by overlap tokens while guaranteeing forward progress
        if overlap > 0 and len(cur_items) > 1:
            back = 0
            acc = 0
            while back < len(cur_items) - 1 and acc < overlap:
                acc += cur_items[len(cur_items) - 1 - back][2]
                back += 1
            i = max(start_i + 1, i - back)

    return chunks
