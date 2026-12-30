import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import Message

from lectra.bot.handlers.artifacts import _send_pdf, handle_artifact_cb
from lectra.db.repository import Repository, compute_l2_cache_key
from lectra.export.file_cache import ExportFileCache
from lectra.export.pdf_exporter import (
    PDF_CACHE_VERSION,
    artifact_to_pdf_payload,
    build_pdf_payload,
    build_study_guide_pdf_payload,
    has_structured_study_content,
    render_pdf_with_typst,
    strip_timestamps,
    text_to_clean_paragraphs,
)
from lectra.llm.prompts import PROMPT_VERSION
from lectra.llm.providers import MockLLMProvider
from lectra.llm.router import LLMRouter

_RAW_TS_PATTERN = re.compile(r"\[\s*\d{1,2}:\d{2}(?::\d{2})?\s*\]|\d{2}:\d{2}:\d{2}")


def _make_cb(user_id: int, data: str) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.answer = AsyncMock()
    msg = MagicMock(spec=Message)
    msg.message_id = 88
    msg.chat = MagicMock()
    msg.chat.id = user_id
    status_msg = MagicMock(spec=Message)
    status_msg.delete = AsyncMock()
    msg.answer = AsyncMock(return_value=status_msg)
    msg.answer_document = AsyncMock()
    cb.message = msg
    return cb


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
        kind_label="جزوه تحلیلی و آموزشی",
        meta_line=None,
        summary=malicious,
        sections=[{"timestamp": "00:00:10", "heading": malicious, "body": malicious, "bullets": [malicious]}],
        questions=None,
        terms=None,
        paragraphs=None,
    )
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "null" not in serialized
    assert "timestamp" not in serialized
    assert payload["title"] == malicious
    assert payload["summary"] == malicious


def test_build_study_guide_pdf_payload_is_analytical_and_never_dumps_raw_transcript():
    payload = build_study_guide_pdf_payload(
        key_points={
            "title_fa": "[00:00] ساختمان داده",
            "executive_summary_fa": "[00:00:15] تحلیل علت‌ومعلولی تعادل در درخت‌های جستجو.",
            "learning_objectives": ["درک چرخش‌های AVL", "محاسبه ضریب تعادل"],
            "sections": [
                {
                    "timestamp": "00:01:23",
                    "heading": "درخت AVL",
                    "body": "برای جلوگیری از تخریب درخت به لیست پیوندی، ارتفاع هر گره کنترل می‌شود.",
                    "bullets": ["[00:02:00] پیچیدگی: ارتفاع همیشه O(log n) است."],
                    "example": "درج ۳ عدد مرتب ۱۰، ۲۰، ۳۰ نیاز به چرخش چپ دارد.",
                    "code_or_formula": "BF(v) = height(L) - height(R)",
                }
            ],
            "comparisons": [
                {"topic": "AVL در برابر Red-Black", "items": ["AVL جستجوی سریع‌تری دارد."]}
            ],
            "key_takeaways": ["پیش‌شرط اصلی: شرط تعادل در تمام گره‌ها"],
            "technical_terms": [
                {"term": "Balance Factor", "fa": "ضریب تعادل", "note": "اختلاف ارتفاع زیردرخت‌ها"}
            ],
        },
        cheat_sheet={
            "key_definitions": ["تعریف درخت دودویی جستجو"],
            "formulas": ["BF = h(left) - h(right)"],
            "exam_traps": ["چرخش دوگانه در حالت LR فراموش نشود."],
            "comparisons": [
                {"topic": "AVL در برابر Red-Black", "points": ["تکراری نباید دوباره بیاید"]},
                {"topic": "BST در برابر Heap", "points": ["Heap فقط بیشینه/کمینه می‌دهد."]},
            ],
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
    assert has_structured_study_content(payload) is True
    assert payload["learning_objectives"] == ["درک چرخش‌های AVL", "محاسبه ضریب تعادل"]
    assert payload["sections"][0]["body"].startswith("برای جلوگیری")
    assert payload["sections"][0]["example"].startswith("درج ۳ عدد")
    assert payload["sections"][0]["code_or_formula"] == "BF(v) = height(L) - height(R)"
    assert len(payload["comparisons"]) == 1
    assert len(payload["cheat_sheet"]["comparisons"]) == 1
    assert payload["cheat_sheet"]["formulas"] == ["BF = h(left) - h(right)", "T(n) = O(log n)"]
    assert payload["key_takeaways"] == ["پیش‌شرط اصلی: شرط تعادل در تمام گره‌ها"]
    assert payload["paragraphs"] == []

    # Empty structured inputs must NOT dump transcript text.
    empty_payload = build_study_guide_pdf_payload(fallback_title="جلسه بدون تحلیل")
    assert has_structured_study_content(empty_payload) is False
    assert empty_payload["paragraphs"] == []


def test_translation_and_clean_paragraphs_strip_timestamps():
    raw_lines = "\n".join(
        [f"[00:0{i}:10] جمله شماره {i} درباره مبحث کلاس است." for i in range(5)]
    )
    paras = text_to_clean_paragraphs(raw_lines, max_para_chars=120)
    assert 1 <= len(paras) < 5
    assert not _RAW_TS_PATTERN.search(" ".join(p["text"] for p in paras))

    tr_payload = artifact_to_pdf_payload(
        "translation_fa",
        {"title_fa": "ترجمه جلسه", "paragraphs": [{"start_sec": 75.0, "text_fa": "[00:01:15] ترجمه روان."}]},
    )
    assert tr_payload["paragraphs"] == [{"text": "ترجمه روان."}]
    assert not _RAW_TS_PATTERN.search(json.dumps(tr_payload, ensure_ascii=False))


def test_lecture_pdf_template_security_rtl_and_analytical_sections():
    tpl = Path(__file__).resolve().parents[2] / "assets" / "templates" / "lecture_pdf.typ"
    content = tpl.read_text(encoding="utf-8")
    assert '#let data = json("data.json")' in content
    assert "dir: rtl" in content
    assert 'lang: "fa"' in content
    assert 'font: "Vazirmatn"' in content
    assert '.at("timestamp"' not in content
    assert '"medium"' not in content
    assert '"semibold"' not in content
    assert "خلاصه تحلیلی و هدف جلسه" in content
    assert "تحلیل موضوعی سرفصل‌ها" in content
    assert "مقایسه‌ها و تمایزهای کلیدی" in content
    assert "تقلب‌نامه و نکات امتحانی" in content
    assert "جمع‌بندی و نکات طلایی" in content
    assert "واژه‌نامه و مفاهیم کلیدی" in content
    assert 'data.at("kind_label", default: "") == "ترجمه فارسی جلسه"' in content


@pytest.mark.asyncio
async def test_send_pdf_cache_version_v3_invalidates_stale_v2(tmp_path: Path):
    cache = ExportFileCache(tmp_path)
    cache.put(100, 42, "kp_v2", "pdf", b"%PDF-old-v2")
    assert PDF_CACHE_VERSION == "v3"
    assert PROMPT_VERSION == "v2.0.0"

    msg = AsyncMock()
    callback = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=100))
    settings = SimpleNamespace(
        resolved_export_cache_dir=tmp_path,
        typst_bin=Path("/usr/bin/typst"),
        pdf_template_path=Path("/app/assets/templates/lecture_pdf.typ"),
        fonts_dir=Path("/app/assets/fonts"),
        pdf_timeout_sec=10.0,
    )
    payload = build_study_guide_pdf_payload(key_points={"title_fa": "جدید", "executive_summary_fa": "تحلیل"})

    with patch(
        "lectra.bot.handlers.artifacts.render_pdf_with_typst",
        new=AsyncMock(return_value=b"%PDF-new-v3"),
    ) as mock_render:
        await _send_pdf(callback, 42, "kp", payload, "lectra_42_study_guide.pdf", settings)
        mock_render.assert_awaited_once()
        await _send_pdf(callback, 42, "kp", payload, "lectra_42_study_guide.pdf", settings)
        mock_render.assert_awaited_once()

    assert cache.get(100, 42, "kp_v3", "pdf") == b"%PDF-new-v3"


@pytest.mark.asyncio
async def test_pdf_click_triggers_on_demand_synthesis_for_missing_or_stale_jobs(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(10, "u10", "User10")
        tid_missing = await repo.save_transcript(
            audio_sha256="sha_missing",
            scope_owner_id=10,
            canonical_url_hash=None,
            source_domain="upload",
            title="Old Lecture",
            duration_sec=300.0,
            detected_lang="fa",
            lang_confidence=0.99,
            asr_backend="groq",
            asr_model="whisper-large-v3-turbo",
            plain_text="جمله محاوره‌ای خام که نباید مستقیم داخل PDF برود.",
            segments_json="[]",
            word_count=9,
            processing_ms=10,
        )
        jid_missing = await repo.create_job(10, 10, "upload", "telegram_upload", None, "old.mp3")
        await repo.update_job_state(jid_missing, "COMPLETED", transcript_id=tid_missing)

        tid_stale = await repo.save_transcript(
            audio_sha256="sha_stale",
            scope_owner_id=10,
            canonical_url_hash=None,
            source_domain="upload",
            title="V1 Lecture",
            duration_sec=300.0,
            detected_lang="fa",
            lang_confidence=0.99,
            asr_backend="groq",
            asr_model="whisper-large-v3-turbo",
            plain_text="متن جلسه قدیمی",
            segments_json="[]",
            word_count=3,
            processing_ms=10,
        )
        t_stale = await repo.get_transcript(tid_stale)
        old_key = compute_l2_cache_key(t_stale["transcript_sha256"], "v1.0.0", "key_points", "fa")
        await repo.save_artifact(
            cache_key=old_key,
            transcript_id=tid_stale,
            task_mode="key_points",
            prompt_version="v1.0.0",
            target_lang="fa",
            provider="gemini",
            model_id="gemini-helium",
            content_md="# قدیمی",
            content_json='{"title_fa":"نسخه ۱","executive_summary_fa":"خلاصه قدیمی","sections":[{"heading":"فصل ۱","bullets":["نکته"]}]}',
        )
        jid_stale = await repo.create_job(10, 10, "upload", "telegram_upload", None, "v1.mp3")
        await repo.update_job_state(jid_stale, "COMPLETED", transcript_id=tid_stale)

        settings = SimpleNamespace(
            resolved_export_cache_dir=tmp_path / "cache",
            typst_bin=Path("/usr/bin/typst"),
            pdf_template_path=Path("/app/assets/templates/lecture_pdf.typ"),
            fonts_dir=Path("/app/assets/fonts"),
            pdf_timeout_sec=10.0,
        )

        # 1) Missing key_points + NO LLM providers -> clear Persian notice, NEVER calls Typst!
        cb_fail = _make_cb(10, f"a:{jid_missing}:tr:pdf")
        empty_router = LLMRouter([])
        with patch("lectra.bot.handlers.artifacts.render_pdf_with_typst", new=AsyncMock()) as mock_render:
            await handle_artifact_cb(cb_fail, repo, settings, empty_router)
            mock_render.assert_not_awaited()
        assert any(
            "در دسترس نیست" in call.args[0]
            for call in cb_fail.message.answer.await_args_list
        )

        # 2) Missing key_points + healthy LLM -> synthesizes v2.0.0 on demand, saves, renders, caches!
        live_router = LLMRouter([MockLLMProvider()])
        spy_kp = AsyncMock(wraps=live_router.generate_key_points)
        live_router.generate_key_points = spy_kp
        cb_gen = _make_cb(10, f"a:{jid_missing}:tr:pdf")
        with patch(
            "lectra.bot.handlers.artifacts.render_pdf_with_typst",
            new=AsyncMock(return_value=b"%PDF-analytical-v3"),
        ) as mock_render:
            await handle_artifact_cb(cb_gen, repo, settings, live_router)
            assert spy_kp.await_count == 1
            mock_render.assert_awaited_once()
            rendered_payload = mock_render.await_args.args[0]
            assert rendered_payload["paragraphs"] == []
            assert "جمله محاوره‌ای خام" not in json.dumps(rendered_payload, ensure_ascii=False)
            assert rendered_payload["sections"][0]["body"]

            # Repeat click hits kp_v3 cache with ZERO LLM and ZERO Typst calls.
            cb_hit = _make_cb(10, f"a:{jid_missing}:kp:pdf")
            await handle_artifact_cb(cb_hit, repo, settings, live_router)
            assert spy_kp.await_count == 1
            assert mock_render.await_count == 1

        saved_art = await repo.get_artifact_for_transcript(tid_missing, "key_points")
        assert saved_art is not None
        assert saved_art["prompt_version"] == PROMPT_VERSION

        # 3) Stale v1.0.0 + LLM unavailable -> falls back to structured v1.0.0 (never raw transcript!)
        cb_stale = _make_cb(10, f"a:{jid_stale}:kp:pdf")
        with patch(
            "lectra.bot.handlers.artifacts.render_pdf_with_typst",
            new=AsyncMock(return_value=b"%PDF-legacy-structured"),
        ) as mock_render:
            await handle_artifact_cb(cb_stale, repo, settings, empty_router)
            mock_render.assert_awaited_once()
            p_stale = mock_render.await_args.args[0]
            assert p_stale["title"] == "نسخه ۱"
            assert p_stale["paragraphs"] == []
    finally:
        await repo.close()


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
    assert '#read("/app/.env")' not in captured_typ_content[0]
    assert '#read(\\"/app/.env\\")' in captured_json_content[0]
