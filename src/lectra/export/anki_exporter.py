"""Anki flashcards CSV exporter encoded as UTF-8 with BOM (utf-8-sig)."""

from __future__ import annotations

import csv
import io
import re

from lectra.llm.schemas import AnkiDeckOutput

_TAG_BAD_RE = re.compile(r"\s+")


def _sanitize_tag(tag: str) -> str:
    cleaned = _TAG_BAD_RE.sub("_", (tag or "").strip())
    return cleaned.replace(",", "_").strip("_")


def export_anki_csv(deck: AnkiDeckOutput) -> bytes:
    """Exports front,back,tags CSV encoded with UTF-8 BOM for direct Anki import."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for card in deck.cards:
        tags_str = " ".join(t for t in (_sanitize_tag(raw) for raw in card.tags) if t)
        writer.writerow([card.front.strip(), card.back.strip(), tags_str])
    return buf.getvalue().encode("utf-8-sig")
