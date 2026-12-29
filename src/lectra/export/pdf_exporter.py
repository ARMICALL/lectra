"""Sandboxed Typst Persian RTL PDF exporter using strict JSON-only data binding."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from lectra.llm.chunker import format_hhmmss


class PDFExportError(RuntimeError):
    """Raised when Typst PDF compilation fails or times out."""


def _str(val: Any) -> str:
    return "" if val is None else str(val)


def build_pdf_payload(
    *,
    title: str | None,
    kind_label: str,
    meta_line: str | None = None,
    summary: str | None = None,
    sections: list[dict[str, Any]] | None = None,
    questions: list[dict[str, Any]] | None = None,
    terms: list[dict[str, Any]] | None = None,
    paragraphs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produces a JSON-safe payload with zero null values for assets/templates/lecture_pdf.typ."""
    return {
        "title": _str(title) or "جزوه کلاس",
        "kind_label": _str(kind_label),
        "meta_line": _str(meta_line),
        "summary": _str(summary),
        "sections": [
            {
                "timestamp": _str(s.get("timestamp")),
                "heading": _str(s.get("heading")),
                "body": _str(s.get("body")),
                "bullets": [_str(b) for b in (s.get("bullets") or [])],
            }
            for s in (sections or [])
        ],
        "questions": [
            {
                "question": _str(q.get("question")),
                "answer_hint": _str(q.get("answer_hint")),
                "timestamp": _str(q.get("timestamp")),
            }
            for q in (questions or [])
        ],
        "terms": [
            {
                "term": _str(t.get("term")),
                "fa": _str(t.get("fa")),
                "note": _str(t.get("note")),
            }
            for t in (terms or [])
        ],
        "paragraphs": [
            {
                "timestamp": _str(p.get("timestamp")),
                "text": _str(p.get("text")),
            }
            for p in (paragraphs or [])
        ],
    }


def artifact_to_pdf_payload(
    task_mode: str, data: dict[str, Any], meta_line: str = ""
) -> dict[str, Any]:
    if task_mode == "key_points":
        return build_pdf_payload(
            title=data.get("title_fa"),
            kind_label="نکات کلیدی و خلاصه جلسه",
            meta_line=meta_line,
            summary=data.get("executive_summary_fa"),
            sections=data.get("sections"),
            terms=data.get("technical_terms"),
        )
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
            {
                "timestamp": format_hhmmss(float(p.get("start_sec", 0.0))),
                "text": p.get("text_fa", ""),
            }
            for p in (data.get("paragraphs") or [])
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
