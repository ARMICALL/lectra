"""Sandboxed Typst Persian RTL study-guide PDF exporter (JSON-only data binding)."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

# Bump whenever the Typst template or payload layout changes so stale cached PDFs regenerate.
PDF_CACHE_VERSION = "v2"

_RANGE_CUE_RE = re.compile(
    r"\b\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\s*-->\s*\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\b"
)
_BRACKETED_TS_RE = re.compile(r"\[\s*\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\s*\]")
_LEADING_BARE_TS_RE = re.compile(
    r"(?m)^\s*(?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{1,3})?\s*(?:[-–—:|]\s*|\s+)"
)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


class PDFExportError(RuntimeError):
    """Raised when Typst PDF compilation fails or times out."""


def _str(val: Any) -> str:
    return "" if val is None else str(val)


def strip_timestamps(text: Any) -> str:
    """Removes raw subtitle/audio timestamp cues while preserving Persian prose and math."""
    raw = _str(text)
    if not raw:
        return ""
    cleaned = _RANGE_CUE_RE.sub("", raw)
    cleaned = _BRACKETED_TS_RE.sub("", cleaned)
    cleaned = _LEADING_BARE_TS_RE.sub("", cleaned)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(lines).strip()


def _clean_str_list(items: Any) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    for item in items:
        cleaned = strip_timestamps(item)
        if cleaned:
            out.append(cleaned)
    return out


def text_to_clean_paragraphs(text: str, *, max_para_chars: int = 550) -> list[dict[str, str]]:
    """Converts raw transcript text into clean, timestamp-free flowing paragraphs."""
    cleaned = strip_timestamps(text)
    if not cleaned:
        return []

    raw_lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not raw_lines:
        return []

    paragraphs: list[dict[str, str]] = []
    buf: list[str] = []
    buf_len = 0
    for line in raw_lines:
        if buf and buf_len + len(line) + 1 > max_para_chars:
            paragraphs.append({"text": " ".join(buf)})
            buf = []
            buf_len = 0
        buf.append(line)
        buf_len += len(line) + 1
    if buf:
        paragraphs.append({"text": " ".join(buf)})
    return paragraphs


def _normalize_cheat_sheet(cheat_sheet: dict[str, Any] | None) -> dict[str, Any]:
    cs = cheat_sheet if isinstance(cheat_sheet, dict) else {}
    raw_comps = cs.get("comparisons") or []
    comparisons = [
        {
            "topic": strip_timestamps(c.get("topic")),
            "points": _clean_str_list(c.get("points")),
        }
        for c in raw_comps
        if isinstance(c, dict) and (strip_timestamps(c.get("topic")) or _clean_str_list(c.get("points")))
    ]
    return {
        "key_definitions": _clean_str_list(cs.get("key_definitions")),
        "formulas": _clean_str_list(cs.get("formulas")),
        "exam_traps": _clean_str_list(cs.get("exam_traps")),
        "comparisons": comparisons,
    }


def build_pdf_payload(
    *,
    title: str | None,
    kind_label: str,
    meta_line: str | None = None,
    summary: str | None = None,
    sections: list[dict[str, Any]] | None = None,
    cheat_sheet: dict[str, Any] | None = None,
    questions: list[dict[str, Any]] | None = None,
    terms: list[dict[str, Any]] | None = None,
    paragraphs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produces a JSON-safe, timestamp-free payload for assets/templates/lecture_pdf.typ."""
    clean_sections = []
    for s in sections or []:
        if not isinstance(s, dict):
            continue
        heading = strip_timestamps(s.get("heading"))
        body = strip_timestamps(s.get("body"))
        bullets = _clean_str_list(s.get("bullets"))
        if heading or body or bullets:
            clean_sections.append(
                {
                    "heading": heading,
                    "body": body,
                    "bullets": bullets,
                }
            )

    clean_questions = []
    for q in questions or []:
        if not isinstance(q, dict):
            continue
        q_text = strip_timestamps(q.get("question"))
        if q_text:
            clean_questions.append(
                {
                    "question": q_text,
                    "answer_hint": strip_timestamps(q.get("answer_hint")),
                }
            )

    clean_terms = []
    for t in terms or []:
        if not isinstance(t, dict):
            continue
        term = _str(t.get("term")).strip()
        fa = _str(t.get("fa")).strip()
        note = strip_timestamps(t.get("note"))
        if term or fa:
            clean_terms.append({"term": term, "fa": fa, "note": note})

    clean_paragraphs = []
    for p in paragraphs or []:
        if not isinstance(p, dict):
            continue
        txt = strip_timestamps(p.get("text"))
        if txt:
            clean_paragraphs.append({"text": txt})

    return {
        "title": strip_timestamps(title) or "جزوه مطالعه",
        "kind_label": _str(kind_label).strip(),
        "meta_line": _str(meta_line).strip(),
        "summary": strip_timestamps(summary),
        "sections": clean_sections,
        "cheat_sheet": _normalize_cheat_sheet(cheat_sheet),
        "questions": clean_questions,
        "terms": clean_terms,
        "paragraphs": clean_paragraphs,
    }


def build_study_guide_pdf_payload(
    *,
    key_points: dict[str, Any] | None = None,
    cheat_sheet: dict[str, Any] | None = None,
    exam_points: dict[str, Any] | None = None,
    fallback_title: str | None = None,
    fallback_plain_text: str = "",
    meta_line: str = "",
) -> dict[str, Any]:
    """Combines structured LLM study artifacts into a unified Gemini-style study guide payload."""
    kp = key_points if isinstance(key_points, dict) else {}
    ex = exam_points if isinstance(exam_points, dict) else {}
    cs = _normalize_cheat_sheet(cheat_sheet)

    title = kp.get("title_fa") or ex.get("title_fa") or fallback_title or "جزوه مطالعه"
    summary = kp.get("executive_summary_fa") or ""
    sections = list(kp.get("sections") or [])
    terms = list(kp.get("technical_terms") or [])
    questions = list(ex.get("high_yield_questions") or [])

    # Enrich cheat sheet formulas with exam_points formulas if not already duplicated.
    ex_formulas = _clean_str_list(ex.get("formulas_or_definitions"))
    if ex_formulas:
        seen = {f.lower() for f in cs["formulas"]}
        for item in ex_formulas:
            if item.lower() not in seen:
                cs["formulas"].append(item)
                seen.add(item.lower())

    # If no structured key_points exist, gracefully fall back to high_yield_topics or clean prose.
    paragraphs: list[dict[str, str]] = []
    if not sections and ex.get("high_yield_topics"):
        sections.append({"heading": "مباحث پرتکرار امتحان", "bullets": ex["high_yield_topics"]})
    if not summary and not sections and fallback_plain_text:
        paragraphs = text_to_clean_paragraphs(fallback_plain_text)

    kind_label = "جزوه جامع مطالعه" if (summary or sections) else "متن پاک‌سازی‌شده جلسه"
    return build_pdf_payload(
        title=title,
        kind_label=kind_label,
        meta_line=meta_line,
        summary=summary,
        sections=sections,
        cheat_sheet=cs,
        questions=questions,
        terms=terms,
        paragraphs=paragraphs,
    )


def artifact_to_pdf_payload(
    task_mode: str, data: dict[str, Any], meta_line: str = ""
) -> dict[str, Any]:
    if task_mode == "key_points":
        return build_study_guide_pdf_payload(key_points=data, meta_line=meta_line)
    if task_mode == "exam_points":
        secs: list[dict[str, Any]] = []
        if data.get("high_yield_topics"):
            secs.append({"heading": "مباحث پرتکرار امتحان", "bullets": data["high_yield_topics"]})
        if data.get("formulas_or_definitions"):
            secs.append({"heading": "فرمول‌ها و تعاریف کلیدی", "bullets": data["formulas_or_definitions"]})
        return build_pdf_payload(
            title=data.get("title_fa"),
            kind_label="نکات و سوالات امتحانی",
            meta_line=meta_line,
            sections=secs,
            questions=data.get("high_yield_questions"),
        )
    if task_mode == "si_digest":
        secs = []
        if data.get("prerequisites"):
            secs.append({"heading": "پیش‌نیازها", "bullets": data["prerequisites"]})
        secs.extend(data.get("worked_steps") or [])
        if data.get("common_pitfalls"):
            secs.append({"heading": "اشتباهات رایج دانشجویان", "bullets": data["common_pitfalls"]})
        if data.get("self_check"):
            secs.append({"heading": "سوالات خودارزیابی", "bullets": data["self_check"]})
        return build_pdf_payload(
            title=data.get("title_fa"),
            kind_label="جزوه فشرده SI",
            meta_line=meta_line,
            summary=data.get("core_idea_fa"),
            sections=secs,
        )
    if task_mode == "translation_fa":
        paras = [
            {"text": p.get("text_fa", "")}
            for p in (data.get("paragraphs") or [])
            if isinstance(p, dict)
        ]
        return build_pdf_payload(
            title=data.get("title_fa"),
            kind_label="ترجمه فارسی جلسه",
            meta_line=meta_line,
            paragraphs=paras,
        )
    return build_pdf_payload(title="خروجی جلسه", kind_label=task_mode, meta_line=meta_line)


async def render_pdf_with_typst(
    payload: dict[str, Any],
    *,
    typst_bin: Path,
    template_path: Path,
    fonts_dir: Path,
    timeout_sec: float = 30.0,
) -> bytes:
    """Compiles static lecture_pdf.typ against isolated data.json inside a disposable sandbox."""
    if not template_path.is_file():
        raise PDFExportError("Typst template file missing")

    sandbox = Path(tempfile.mkdtemp(prefix="lectra_typst_"))
    try:
        tpl_dst = sandbox / "lecture_pdf.typ"
        data_dst = sandbox / "data.json"
        out_pdf = sandbox / "out.pdf"

        # Copy static template verbatim; ALL dynamic strings live strictly inside data.json.
        shutil.copyfile(template_path, tpl_dst)
        data_dst.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        cmd = [
            str(typst_bin),
            "compile",
            "--root",
            str(sandbox),
            "--ignore-system-fonts",
            "--font-path",
            str(fonts_dir),
            str(tpl_dst),
            str(out_pdf),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise PDFExportError("Typst PDF compilation timed out") from exc

        if proc.returncode != 0 or not out_pdf.exists():
            raise PDFExportError(
                f"Typst failed (code {proc.returncode}): {stderr.decode('utf-8', errors='replace')[:300]}"
            )
        return out_pdf.read_bytes()
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)
