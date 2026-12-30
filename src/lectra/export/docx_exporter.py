"""Editable RTL Persian Word (.docx) exporter built with python-docx and true OOXML RTL flags."""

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
RTL_BASE_STYLES = ("Normal", "Heading 1", "Heading 2", "Heading 3", "List Bullet", "List Number")
DOCX_CACHE_KIND = "summary_rtl_v2"


def _set_bidi_flag(parent_el, tag: str) -> None:
    el = parent_el.find(qn(tag))
    if el is None:
        el = OxmlElement(tag)
        parent_el.append(el)
    el.set(qn("w:val"), "1")


def _set_jc_right(p_pr) -> None:
    jc = p_pr.find(qn("w:jc"))
    if jc is None:
        jc = OxmlElement("w:jc")
        p_pr.append(jc)
    jc.set(qn("w:val"), "right")


def _set_rfonts(r_pr, font_name: str) -> None:
    r_fonts = r_pr.find(qn("w:rFonts"))
    if r_fonts is None:
        r_fonts = OxmlElement("w:rFonts")
        r_pr.insert(0, r_fonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        r_fonts.set(qn(attr), font_name)


def _set_lang_fa(r_pr) -> None:
    lang = r_pr.find(qn("w:lang"))
    if lang is None:
        lang = OxmlElement("w:lang")
        r_pr.append(lang)
    lang.set(qn("w:val"), "en-US")
    lang.set(qn("w:bidi"), "fa-IR")


def _set_sz_cs(r_pr, size_pt: float) -> None:
    half_pts = str(round(size_pt * 2))
    sz = r_pr.find(qn("w:sz"))
    if sz is None:
        sz = OxmlElement("w:sz")
        r_pr.append(sz)
    sz.set(qn("w:val"), half_pts)
    sz_cs = r_pr.find(qn("w:szCs"))
    if sz_cs is None:
        sz_cs = OxmlElement("w:szCs")
        r_pr.append(sz_cs)
    sz_cs.set(qn("w:val"), half_pts)


def _set_paragraph_rtl(paragraph) -> None:
    """Marks a Word paragraph as right-to-left (w:bidi) with right alignment."""
    p_pr = paragraph._p.get_or_add_pPr()
    _set_bidi_flag(p_pr, "w:bidi")
    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    _set_jc_right(p_pr)


def _set_run_rtl(
    run,
    *,
    font_name: str = DEFAULT_FA_FONT,
    size_pt: float | None = None,
    bold: bool = False,
) -> None:
    """Configures w:rFonts, w:b/w:bCs, w:sz/w:szCs, w:rtl, and w:lang for Persian RTL runs."""
    run.bold = bold
    run.font.name = font_name
    if size_pt is not None:
        run.font.size = Pt(size_pt)
    r_pr = run._r.get_or_add_rPr()
    _set_rfonts(r_pr, font_name)
    if bold:
        _set_bidi_flag(r_pr, "w:bCs")
    if size_pt is not None:
        _set_sz_cs(r_pr, size_pt)
    _set_bidi_flag(r_pr, "w:rtl")
    _set_lang_fa(r_pr)


def _set_section_rtl(section) -> None:
    """Sets w:bidi on section properties so page flow and columns are RTL."""
    _set_bidi_flag(section._sectPr, "w:bidi")


def _set_table_rtl(table) -> None:
    """Sets w:bidiVisual on tblPr so table columns flow right-to-left."""
    tbl_pr = table._tbl.tblPr
    if tbl_pr is None:
        tbl_pr = OxmlElement("w:tblPr")
        table._tbl.insert(0, tbl_pr)
    _set_bidi_flag(tbl_pr, "w:bidiVisual")


def _configure_rtl_styles(doc: Document, *, font_name: str = DEFAULT_FA_FONT) -> None:
    """Applies RTL defaults across document sections, docDefaults, and base Word styles."""
    for section in doc.sections:
        _set_section_rtl(section)

    styles_el = doc.styles.element
    doc_defaults = styles_el.find(qn("w:docDefaults"))
    if doc_defaults is not None:
        p_pr_def = doc_defaults.find(qn("w:pPrDefault"))
        if p_pr_def is not None:
            p_pr = p_pr_def.find(qn("w:pPr"))
            if p_pr is None:
                p_pr = OxmlElement("w:pPr")
                p_pr_def.append(p_pr)
            _set_bidi_flag(p_pr, "w:bidi")
            _set_jc_right(p_pr)
        r_pr_def = doc_defaults.find(qn("w:rPrDefault"))
        if r_pr_def is not None:
            r_pr = r_pr_def.find(qn("w:rPr"))
            if r_pr is None:
                r_pr = OxmlElement("w:rPr")
                r_pr_def.append(r_pr)
            _set_rfonts(r_pr, font_name)
            _set_bidi_flag(r_pr, "w:rtl")
            _set_lang_fa(r_pr)

    for style_name in RTL_BASE_STYLES:
        try:
            style = doc.styles[style_name]
        except KeyError:
            continue
        s_el = style.element
        p_pr = s_el.find(qn("w:pPr"))
        if p_pr is None:
            p_pr = OxmlElement("w:pPr")
            s_el.append(p_pr)
        _set_bidi_flag(p_pr, "w:bidi")
        _set_jc_right(p_pr)
        try:
            style.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        except AttributeError:
            pass
        r_pr = s_el.find(qn("w:rPr"))
        if r_pr is None:
            r_pr = OxmlElement("w:rPr")
            s_el.append(r_pr)
        _set_rfonts(r_pr, font_name)
        _set_bidi_flag(r_pr, "w:rtl")
        _set_lang_fa(r_pr)


def _add_rtl_paragraph(
    doc: Document,
    text: str,
    *,
    style: str | None = None,
    size_pt: float = 11.0,
    bold: bool = False,
    space_after_pt: float = 6.0,
) -> None:
    p = doc.add_paragraph(style=style) if style else doc.add_paragraph()
    _set_paragraph_rtl(p)
    p.paragraph_format.space_after = Pt(space_after_pt)
    run = p.add_run(text)
    _set_run_rtl(run, size_pt=size_pt, bold=bold)


def _add_rtl_terms_table(doc: Document, terms: list[dict[str, Any]]) -> None:
    """Renders technical terms in a right-to-left OOXML table (w:bidiVisual)."""
    table = doc.add_table(rows=1, cols=3)
    table.style = "Table Grid"
    _set_table_rtl(table)

    headers = ("معادل فارسی", "اصطلاح انگلیسی", "توضیح")
    for idx, label in enumerate(headers):
        cell_p = table.rows[0].cells[idx].paragraphs[0]
        cell_p.clear()
        _set_paragraph_rtl(cell_p)
        run = cell_p.add_run(label)
        _set_run_rtl(run, size_pt=10.5, bold=True)

    for term in terms:
        if not isinstance(term, dict):
            continue
        t_fa = str(term.get("fa") or "").strip()
        t_en = str(term.get("term") or "").strip()
        t_note = str(term.get("note") or "").strip()
        if not (t_fa or t_en or t_note):
            continue
        row = table.add_row()
        for idx, val in enumerate((t_fa or "—", t_en or "—", t_note or "—")):
            cell_p = row.cells[idx].paragraphs[0]
            cell_p.clear()
            _set_paragraph_rtl(cell_p)
            run = cell_p.add_run(val)
            _set_run_rtl(run, size_pt=10.0, bold=(idx == 0))


def build_lecture_docx(
    *,
    tmp_dir: Path,
    title: str,
    meta_line: str,
    key_points_json: dict[str, Any] | None = None,
    plain_text: str = "",
) -> Path:
    """Creates a true RTL Persian .docx file in tmp_dir and returns its Path (caller must delete)."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_path = tempfile.mkstemp(prefix="lectra_doc_", suffix=".docx", dir=str(tmp_dir))
    os.close(fd)
    out_path = Path(raw_path)

    try:
        doc = Document()
        _configure_rtl_styles(doc)

        # Title & Metadata
        _add_rtl_paragraph(
            doc,
            title or "جزوه جلسه آموزشی",
            style="Heading 1",
            size_pt=18.0,
            bold=True,
            space_after_pt=4.0,
        )
        if meta_line:
            _add_rtl_paragraph(doc, meta_line, size_pt=9.5, bold=False, space_after_pt=12.0)

        kp = key_points_json or {}
        exec_summary = str(kp.get("executive_summary_fa") or "").strip()
        sections = kp.get("sections") or []
        terms = [t for t in (kp.get("technical_terms") or []) if isinstance(t, dict)]

        if exec_summary:
            _add_rtl_paragraph(
                doc, "خلاصه اجرایی", style="Heading 2", size_pt=13.5, bold=True, space_after_pt=4.0
            )
            _add_rtl_paragraph(doc, exec_summary, size_pt=11.0, space_after_pt=10.0)

        if sections:
            _add_rtl_paragraph(
                doc, "نکات کلیدی جلسه", style="Heading 2", size_pt=13.5, bold=True, space_after_pt=6.0
            )
            for sec in sections:
                if not isinstance(sec, dict):
                    continue
                heading = str(sec.get("heading") or "").strip()
                ts = str(sec.get("timestamp") or "").strip()
                full_heading = f"{heading} ({ts})" if ts and heading else (heading or ts)
                if full_heading:
                    _add_rtl_paragraph(
                        doc,
                        full_heading,
                        style="Heading 3",
                        size_pt=11.5,
                        bold=True,
                        space_after_pt=3.0,
                    )
                for bullet in sec.get("bullets") or []:
                    b_txt = str(bullet).strip()
                    if b_txt:
                        _add_rtl_paragraph(
                            doc, b_txt, style="List Bullet", size_pt=10.5, space_after_pt=2.5
                        )

        if terms:
            _add_rtl_paragraph(
                doc,
                "واژه‌نامه اصطلاحات تخصصی",
                style="Heading 2",
                size_pt=13.5,
                bold=True,
                space_after_pt=4.0,
            )
            _add_rtl_terms_table(doc, terms)

        if not exec_summary and not sections and plain_text.strip():
            _add_rtl_paragraph(
                doc, "متن کامل جلسه", style="Heading 2", size_pt=13.5, bold=True, space_after_pt=4.0
            )
            for para in plain_text.splitlines():
                cleaned = para.strip()
                if cleaned:
                    _add_rtl_paragraph(doc, cleaned, size_pt=10.5, space_after_pt=4.0)

        doc.save(str(out_path))
        return out_path
    except Exception:
        out_path.unlink(missing_ok=True)
        raise
