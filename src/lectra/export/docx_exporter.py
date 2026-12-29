"""Editable RTL Persian Word (.docx) exporter built with python-docx."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

DEFAULT_FA_FONT = "Vazirmatn"


def _set_paragraph_rtl(paragraph) -> None:
    """Marks a Word paragraph as right-to-left (w:bidi) with right alignment."""
    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p_pr = paragraph._p.get_or_add_pPr()
    bidi = p_pr.find(qn("w:bidi"))
    if bidi is None:
        bidi = OxmlElement("w:bidi")
        p_pr.append(bidi)
    bidi.set(qn("w:val"), "1")


def _set_run_rtl(
    run,
    *,
    font_name: str = DEFAULT_FA_FONT,
    size_pt: float | None = None,
    bold: bool = False,
) -> None:
    """Marks a run RTL (w:rtl) and sets ASCII/HAnsi/CS fonts for crisp Persian rendering."""
    run.bold = bold
    run.font.name = font_name
    if size_pt is not None:
        run.font.size = Pt(size_pt)
    r_pr = run._r.get_or_add_rPr()
    r_fonts = r_pr.find(qn("w:rFonts"))
    if r_fonts is None:
        r_fonts = OxmlElement("w:rFonts")
        r_pr.insert(0, r_fonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        r_fonts.set(qn(attr), font_name)
    rtl = r_pr.find(qn("w:rtl"))
    if rtl is None:
        rtl = OxmlElement("w:rtl")
        r_pr.append(rtl)
    rtl.set(qn("w:val"), "1")


def _add_rtl_paragraph(
    doc: Document,
    text: str,
    *,
    size_pt: float = 11.0,
    bold: bool = False,
    space_after_pt: float = 6.0,
) -> None:
    p = doc.add_paragraph()
    _set_paragraph_rtl(p)
    p.paragraph_format.space_after = Pt(space_after_pt)
    run = p.add_run(text)
    _set_run_rtl(run, size_pt=size_pt, bold=bold)


def build_lecture_docx(
    *,
    tmp_dir: Path,
    title: str,
    meta_line: str,
    key_points_json: dict[str, Any] | None = None,
    plain_text: str = "",
) -> Path:
    """Creates an RTL Persian .docx file in tmp_dir and returns its Path (caller must delete)."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_path = tempfile.mkstemp(prefix="lectra_doc_", suffix=".docx", dir=str(tmp_dir))
    os.close(fd)
    out_path = Path(raw_path)

    try:
        doc = Document()
        # Title & Metadata
        _add_rtl_paragraph(doc, title or "جزوه جلسه آموزشی", size_pt=18.0, bold=True, space_after_pt=4.0)
        if meta_line:
            _add_rtl_paragraph(doc, meta_line, size_pt=9.5, bold=False, space_after_pt=12.0)

        kp = key_points_json or {}
        exec_summary = str(kp.get("executive_summary_fa") or "").strip()
        sections = kp.get("sections") or []
        terms = kp.get("technical_terms") or []

        if exec_summary:
            _add_rtl_paragraph(doc, "خلاصه اجرایی", size_pt=13.5, bold=True, space_after_pt=4.0)
            _add_rtl_paragraph(doc, exec_summary, size_pt=11.0, space_after_pt=10.0)

        if sections:
            _add_rtl_paragraph(doc, "نکات کلیدی جلسه", size_pt=13.5, bold=True, space_after_pt=6.0)
            for sec in sections:
                if not isinstance(sec, dict):
                    continue
                heading = str(sec.get("heading") or "").strip()
                ts = str(sec.get("timestamp") or "").strip()
                full_heading = f"{heading} ({ts})" if ts and heading else (heading or ts)
                if full_heading:
                    _add_rtl_paragraph(doc, full_heading, size_pt=11.5, bold=True, space_after_pt=3.0)
                for bullet in sec.get("bullets") or []:
                    b_txt = str(bullet).strip()
                    if b_txt:
                        _add_rtl_paragraph(doc, f"• {b_txt}", size_pt=10.5, space_after_pt=2.5)

        if terms:
            _add_rtl_paragraph(doc, "واژه‌نامه اصطلاحات تخصصی", size_pt=13.5, bold=True, space_after_pt=4.0)
            for term in terms:
                if not isinstance(term, dict):
                    continue
                t_en = str(term.get("term") or "").strip()
                t_fa = str(term.get("fa") or "").strip()
                t_note = str(term.get("note") or "").strip()
                line = f"• {t_fa} ({t_en})" if (t_fa and t_en) else f"• {t_fa or t_en}"
                if t_note:
                    line += f": {t_note}"
                _add_rtl_paragraph(doc, line, size_pt=10.5, space_after_pt=2.5)

        if not exec_summary and not sections and plain_text.strip():
            _add_rtl_paragraph(doc, "متن کامل جلسه", size_pt=13.5, bold=True, space_after_pt=4.0)
            for para in plain_text.splitlines():
                cleaned = para.strip()
                if cleaned:
                    _add_rtl_paragraph(doc, cleaned, size_pt=10.5, space_after_pt=4.0)

        doc.save(str(out_path))
        return out_path
    except Exception:
        out_path.unlink(missing_ok=True)
        raise
