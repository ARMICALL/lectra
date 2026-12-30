import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from lectra.bot.handlers.artifacts import _send_pdf
from lectra.export.file_cache import ExportFileCache
from lectra.export.pdf_exporter import (
    PDF_CACHE_VERSION,
    artifact_to_pdf_payload,
    build_pdf_payload,
    build_study_guide_pdf_payload,
    render_pdf_with_typst,
    strip_timestamps,
    text_to_clean_paragraphs,
)

_RAW_TS_PATTERN = re.compile(r"\[\s*\d{1,2}:\d{2}(?::\d{2})?\s*\]|\d{2}:\d{2}:\d{2}")


def test_strip_timestamps_removes_cues_and_preserves_persian_and_ratios():
    raw = (
        "00:00:01,250 --> 00:00:04,500\n"
        "[00:01:23] نسبت یادگیری 1:2 مهم است.\n"
        "00:05:10 - توضیح درباره Big-O [01:02]\n"
        "01:02:03: جمع‌بندی نهایی"
    )
    cleaned = strip_timestamps(raw)
    assert "-->" not in cleaned
    assert "[00:01:23]" not in cleaned
    assert "[01:02]" not in cleaned
    assert "00:05:10" not in cleaned
    assert "01:02:03" not in cleaned
    assert "نسبت یادگیری 1:2 مهم است." in cleaned
    assert "توضیح درباره Big-O" in cleaned
    assert "جمع‌بندی نهایی" in cleaned


def test_build_pdf_payload_never_emits_none_and_keeps_injection_literal():
    malicious = '#read("/app/.env") #eval("1+1") [bold] $x^2$ @ref'
    payload = build_pdf_payload(
        title=malicious,
        kind_label="جزوه مطالعه",
        meta_line=None,
        summary=malicious,
        sections=[{"timestamp": "00:00:10", "heading": malicious, "bullets": [malicious]}],
        questions=None,
        terms=None,
        paragraphs=None,
    )
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "null" not in serialized
    assert "timestamp" not in serialized
    assert payload["title"] == malicious
    assert payload["summary"] == malicious


def test_build_study_guide_pdf_payload_combines_artifacts_without_timestamps():
    payload = build_study_guide_pdf_payload(
        key_points={
            "title_fa": "[00:00] ساختمان داده",
            "executive_summary_fa": "[00:00:15] مرور کامل درخت‌های متوازن.",
            "sections": [
                {
                    "timestamp": "00:01:23",
                    "heading": "درخت AVL",
                    "bullets": ["[00:02:00] ارتفاع همیشه O(log n) است."],
                }
            ],
            "technical_terms": [
                {"term": "Balance Factor", "fa": "ضریب تعادل", "note": "اختلاف ارتفاع زیردرخت‌ها"}
            ],
        },
        cheat_sheet={
            "key_definitions": ["تعریف درخت دودویی جستجو"],
            "formulas": ["BF = h(left) - h(right)"],
            "exam_traps": ["چرخش دوگانه در حالت LR فراموش نشود."],
            "comparisons": [{"topic": "AVL در برابر Red-Black", "points": ["AVL متوازن‌تر است."]}],
        },
        exam_points={
            "formulas_or_definitions": ["BF = h(left) - h(right)", "T(n) = O(log n)"],
            "high_yield_questions": [
                {
                    "question": "[00:10:00] پیچیدگی جستجو در AVL چیست؟",
                    "answer_hint": "O(log n)",
                    "timestamp": "00:10:00",
                }
            ],
        },
        meta_line="تاریخ: 2026/12/30 · مدت: ۴۵ دقیقه · زبان: فارسی",
    )
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "null" not in serialized
    assert '"timestamp"' not in serialized
    assert not _RAW_TS_PATTERN.search(serialized)
    assert payload["title"] == "ساختمان داده"
    assert payload["cheat_sheet"]["key_definitions"] == ["تعریف درخت دودویی جستجو"]
    assert payload["cheat_sheet"]["formulas"] == ["BF = h(left) - h(right)", "T(n) = O(log n)"]
    assert payload["cheat_sheet"]["exam_traps"] == ["چرخش دوگانه در حالت LR فراموش نشود."]
    assert payload["cheat_sheet"]["comparisons"][0]["topic"] == "AVL در برابر Red-Black"
    assert payload["questions"][0]["question"] == "پیچیدگی جستجو در AVL چیست؟"
    assert payload["terms"][0]["term"] == "Balance Factor"


def test_study_guide_fallback_and_translation_strip_timestamps():
    raw_lines = "\n".join(
        [f"[00:0{i}:10] جمله شماره {i} درباره مبحث کلاس است." for i in range(5)]
    )
    paras = text_to_clean_paragraphs(raw_lines, max_para_chars=120)
    assert 1 <= len(paras) < 5
    joined = " ".join(p["text"] for p in paras)
    assert not _RAW_TS_PATTERN.search(joined)

    fallback_payload = build_study_guide_pdf_payload(
        fallback_title="جلسه قدیمی",
        fallback_plain_text=raw_lines,
    )
    assert fallback_payload["title"] == "جلسه قدیمی"
    assert fallback_payload["paragraphs"]
    assert not _RAW_TS_PATTERN.search(json.dumps(fallback_payload, ensure_ascii=False))

    tr_payload = artifact_to_pdf_payload(
        "translation_fa",
        {
            "title_fa": "ترجمه جلسه",
            "paragraphs": [
                {"start_sec": 75.0, "text_fa": "[00:01:15] این یک ترجمه روان است."}
            ],
        },
    )
    assert tr_payload["paragraphs"] == [{"text": "این یک ترجمه روان است."}]
    assert not _RAW_TS_PATTERN.search(json.dumps(tr_payload, ensure_ascii=False))


def test_lecture_pdf_template_security_rtl_and_no_timestamps():
    tpl = Path(__file__).resolve().parents[2] / "assets" / "templates" / "lecture_pdf.typ"
    content = tpl.read_text(encoding="utf-8")
    assert '#let data = json("data.json")' in content
    assert "dir: rtl" in content
    assert 'lang: "fa"' in content
    assert 'font: "Vazirmatn"' in content
    assert '.at("timestamp"' not in content
    assert '"medium"' not in content
    assert '"semibold"' not in content


@pytest.mark.asyncio
async def test_send_pdf_cache_version_v2_invalidates_stale_v1(tmp_path: Path):
    cache = ExportFileCache(tmp_path)
    # Seed a legacy v1 cached PDF (unversioned "kp").
    cache.put(100, 42, "kp", "pdf", b"%PDF-old-v1")
    assert PDF_CACHE_VERSION == "v2"

    msg = AsyncMock()
    callback = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=100))
    settings = SimpleNamespace(
        resolved_export_cache_dir=tmp_path,
        typst_bin=Path("/usr/bin/typst"),
        pdf_template_path=Path("/app/assets/templates/lecture_pdf.typ"),
        fonts_dir=Path("/app/assets/fonts"),
        pdf_timeout_sec=10.0,
    )
    payload = build_study_guide_pdf_payload(key_points={"title_fa": "جدید"})

    with patch(
        "lectra.bot.handlers.artifacts.render_pdf_with_typst",
        new=AsyncMock(return_value=b"%PDF-new-v2"),
    ) as mock_render:
        await _send_pdf(callback, 42, "kp", payload, "lectra_42_study_guide.pdf", settings)
        mock_render.assert_awaited_once()
        # Second call hits the v2 cache without recompiling.
        await _send_pdf(callback, 42, "kp", payload, "lectra_42_study_guide.pdf", settings)
        mock_render.assert_awaited_once()

    assert cache.get(100, 42, "kp_v2", "pdf") == b"%PDF-new-v2"


@pytest.mark.asyncio
async def test_render_pdf_with_typst_uses_json_file_and_sandboxed_flags(tmp_path: Path):
    template = tmp_path / "lecture_pdf.typ"
    template.write_text('#let data = json("data.json")\n#data.title', encoding="utf-8")
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    typst_bin = tmp_path / "typst"
    typst_bin.write_text("", encoding="utf-8")

    malicious = '#read("/app/.env")'
    payload = build_pdf_payload(title=malicious, kind_label="خلاصه", summary=malicious)

    captured_cmd: list[str] = []
    captured_typ_content: list[str] = []
    captured_json_content: list[str] = []

    async def fake_exec(*cmd, **kwargs):
        captured_cmd.extend(str(c) for c in cmd)
        root_idx = cmd.index("--root") + 1
        sandbox = Path(cmd[root_idx])
        captured_typ_content.append((sandbox / "lecture_pdf.typ").read_text(encoding="utf-8"))
        captured_json_content.append((sandbox / "data.json").read_text(encoding="utf-8"))
        (sandbox / "out.pdf").write_bytes(b"%PDF-1.7 fake")
        proc = AsyncMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        pdf_bytes = await render_pdf_with_typst(
            payload,
            typst_bin=typst_bin,
            template_path=template,
            fonts_dir=fonts,
        )

    assert pdf_bytes.startswith(b"%PDF-")
    assert "--root" in captured_cmd
    assert "--ignore-system-fonts" in captured_cmd
    # Critical security assertion: untrusted text is ONLY inside data.json, NEVER inside lecture_pdf.typ!
    assert '#read("/app/.env")' not in captured_typ_content[0]
    assert '#read(\\"/app/.env\\")' in captured_json_content[0]
