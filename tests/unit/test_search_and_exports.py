"""Tests for FTS5 global lecture search, Word (.docx) RTL export, and Anki CSV export."""

from __future__ import annotations

import csv
import io
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message
from docx import Document
from docx.oxml.ns import qn

from lectra.bot.export_handlers import handle_export_callback
from lectra.bot.keyboards import parse_export_callback
from lectra.bot.menu_keyboards import build_search_results_keyboard, parse_menu_callback
from lectra.bot.messages_fa import format_search_results_html
from lectra.bot.search_handlers import SearchPromptStore, is_pending_search_query
from lectra.db.repository import Repository, compute_l2_cache_key, sanitize_fts5_query
from lectra.export.anki_exporter import export_anki_csv
from lectra.export.docx_exporter import DOCX_CACHE_KIND, RTL_BASE_STYLES, build_lecture_docx
from lectra.llm.providers import MockLLMProvider
from lectra.llm.router import LLMRouter
from lectra.llm.schemas import AnkiCard, AnkiDeckOutput


def _make_callback(user_id: int, data: str) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.answer = AsyncMock()
    msg = MagicMock(spec=Message)
    status_msg = MagicMock(spec=Message)
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()
    msg.answer = AsyncMock(return_value=status_msg)
    msg.answer_document = AsyncMock()
    cb.message = msg
    return cb


def _make_message(user_id: int, text: str | None) -> MagicMock:
    m = MagicMock(spec=Message)
    m.from_user = MagicMock()
    m.from_user.id = user_id
    m.text = text
    return m


def test_fts5_query_sanitization_handles_special_and_persian_punctuation():
    assert sanitize_fts5_query("") == ""
    assert sanitize_fts5_query('""" *** --- ::: ،؛؟«»') == ""
    q = sanitize_fts5_query('جستجو" AND "دودویی"* -درختی: (يادگيري، كلاس؟)')
    assert '"' in q and "AND" not in q
    assert "یادگیری" in q and "کلاس" in q
    assert "دودویی" in q


@pytest.mark.asyncio
async def test_legacy_migration_backfills_fts5_and_enables_anki(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    # Simulate an older DB lacking transcripts_fts and lacking 'anki' in study_artifacts CHECK
    raw = sqlite3.connect(str(db_path))
    raw.executescript(
        """
        CREATE TABLE users (
            telegram_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            role TEXT NOT NULL DEFAULT 'user', weekly_quota_limit INTEGER NOT NULL DEFAULT 3,
            weekly_used INTEGER NOT NULL DEFAULT 0, quota_window_start TEXT NOT NULL,
            is_banned INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
        );
        CREATE TABLE transcripts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, audio_sha256 TEXT NOT NULL,
            scope_owner_id INTEGER, canonical_url_hash TEXT, source_domain TEXT,
            title TEXT, duration_sec REAL NOT NULL, detected_lang TEXT NOT NULL,
            lang_confidence REAL, asr_backend TEXT NOT NULL, asr_model TEXT NOT NULL,
            transcript_sha256 TEXT NOT NULL, plain_text TEXT NOT NULL,
            segments_json TEXT NOT NULL, word_count INTEGER NOT NULL,
            processing_ms INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, cache_key TEXT NOT NULL UNIQUE,
            transcript_id INTEGER NOT NULL, task_mode TEXT NOT NULL,
            prompt_version TEXT NOT NULL, target_lang TEXT NOT NULL DEFAULT 'fa',
            provider TEXT NOT NULL, model_id TEXT NOT NULL, content_md TEXT NOT NULL,
            content_json TEXT, input_tokens INTEGER, output_tokens INTEGER,
            latency_ms INTEGER, created_at TEXT NOT NULL
        );
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL, progress_message_id INTEGER,
            source_type TEXT NOT NULL, source_domain TEXT, canonical_url_hash TEXT,
            source_label TEXT, telegram_file_id TEXT, state TEXT NOT NULL,
            cache_hit_level INTEGER NOT NULL DEFAULT 0, transcript_id INTEGER,
            error_code TEXT, error_detail_safe TEXT, retry_count INTEGER NOT NULL DEFAULT 0,
            quota_charged INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
            started_at TEXT, finished_at TEXT, updated_at TEXT NOT NULL
        );
        CREATE TABLE study_artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transcript_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('quiz', 'cheat_sheet')),
            content_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(transcript_id, kind)
        );
        INSERT INTO users (telegram_id, quota_window_start, created_at, last_seen_at)
            VALUES (1, '2026-12-28T00:00:00+00:00', '2026-12-28', '2026-12-28');
        INSERT INTO transcripts (
            audio_sha256, scope_owner_id, title, duration_sec, detected_lang,
            asr_backend, asr_model, transcript_sha256, plain_text,
            segments_json, word_count, processing_ms, created_at
        ) VALUES (
            'sha1', 1, 'ساختمان داده', 120.0, 'fa',
            'tinyasr-cli', 'en-fa.tzf', 'tsha1', 'الگوریتم جستجوی دودویی و درخت باینری',
            '[]', 6, 100, '2026-12-28'
        );
        INSERT INTO jobs (
            user_id, chat_id, source_type, state, transcript_id, created_at, updated_at
        ) VALUES (1, 1, 'upload', 'COMPLETED', 1, '2026-12-28', '2026-12-28');
        INSERT INTO study_artifacts (transcript_id, kind, content_json, created_at)
            VALUES (1, 'quiz', '{"questions":[]}', '2026-12-28');
        """
    )
    raw.commit()
    raw.close()

    repo = Repository(db_path)
    await repo.init()
    try:
        # Existing quiz preserved AND new 'anki' kind works
        assert await repo.get_study_artifact(1, "quiz") is not None
        await repo.save_study_artifact(1, "anki", '{"cards":[]}')
        assert await repo.get_study_artifact(1, "anki") is not None

        # Backfilled transcript is immediately searchable even with special chars
        hits = await repo.search_user_lectures(1, 'جستجو" دودویی؟')
        assert len(hits) == 1
        assert hits[0]["job_id"] == 1
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_fts5_search_strictly_isolates_users_and_escapes_html(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(10, "alice", "Alice")
        await repo.upsert_user(20, "bob", "Bob")

        tid_a = await repo.save_transcript(
            audio_sha256="sha_a",
            scope_owner_id=10,
            canonical_url_hash=None,
            source_domain="upload",
            title="Alice Quantum <script>",
            duration_sec=100.0,
            detected_lang="fa",
            lang_confidence=0.95,
            asr_backend="tinyasr-cli",
            asr_model="en-fa.tzf",
            plain_text="توضیح <script>alert(1)</script> درباره سوپرپوزیشن کوانتومی",
            segments_json="[]",
            word_count=6,
            processing_ms=50,
        )
        jid_a = await repo.create_job(10, 10, "upload", "telegram_upload", None, "q.mp3")
        await repo.update_job_state(jid_a, "COMPLETED", transcript_id=tid_a)

        # Failed job must not appear in search
        jid_fail = await repo.create_job(20, 20, "upload", "telegram_upload", None, "bad.mp3")
        await repo.update_job_state(jid_fail, "FAILED", transcript_id=tid_a)

        assert await repo.search_user_lectures(20, "کوانتومی") == []
        alice_hits = await repo.search_user_lectures(10, "کوانتومی")
        assert len(alice_hits) == 1
        assert alice_hits[0]["job_id"] == jid_a

        html_out = format_search_results_html("کوانتومی", alice_hits)
        assert "<script>" not in html_out
        assert "&lt;script&gt;" in html_out
        assert "<b>" in html_out and "</b>" in html_out

        kb = build_search_results_keyboard(alice_hits)
        assert kb.inline_keyboard[0][0].callback_data == f"menu:job:{jid_a}:1"
        assert parse_menu_callback("menu:search").action == "search"
    finally:
        await repo.close()


def test_search_prompt_store_and_passthrough():
    now = [0.0]
    store = SearchPromptStore(ttl_sec=300.0, clock=lambda: now[0])
    store.arm(1)
    assert is_pending_search_query(_make_message(1, "درخت باینری"), store) is True
    assert is_pending_search_query(_make_message(1, "/menu"), store) is False
    assert is_pending_search_query(_make_message(1, "https://aparat.com/v/1"), store) is False
    assert is_pending_search_query(_make_message(1, None), store) is False
    assert store.consume(1) is True
    assert is_pending_search_query(_make_message(1, "دوباره"), store) is False
    store.arm(2)
    now[0] += 301.0
    assert is_pending_search_query(_make_message(2, "منقضی"), store) is False


def test_docx_rtl_generation_and_anki_csv_bom(tmp_path: Path):
    out_docx = build_lecture_docx(
        tmp_dir=tmp_path,
        title="جزوه آزمایشی یادگیری ماشین",
        meta_line="تاریخ: 2026/12/29 | مدت: 10 دقیقه",
        key_points_json={
            "executive_summary_fa": "خلاصه کوتاه فارسی با اصطلاح Gradient Descent.",
            "sections": [
                {"timestamp": "00:00", "heading": "مقدمه", "bullets": ["نکته اول", "نکته دوم"]}
            ],
            "technical_terms": [{"term": "Epoch", "fa": "دوره آموزش", "note": "یک عبور کامل"}],
        },
    )
    assert out_docx.is_file()
    doc = Document(str(out_docx))
    texts = [p.text for p in doc.paragraphs]
    assert any("جزوه آزمایشی یادگیری ماشین" in t for t in texts)
    assert any("خلاصه اجرایی" in t for t in texts)

    # Verify section properties have <w:bidi w:val="1"/>
    for sect in doc.sections:
        sect_bidi = sect._sectPr.find(qn("w:bidi"))
        assert sect_bidi is not None and sect_bidi.get(qn("w:val")) == "1"

    # Verify base styles carry RTL flags, right alignment, and fa-IR bidi language
    for style_name in RTL_BASE_STYLES:
        s_el = doc.styles[style_name].element
        p_pr = s_el.find(qn("w:pPr"))
        assert p_pr is not None
        assert p_pr.find(qn("w:bidi")) is not None
        jc = p_pr.find(qn("w:jc"))
        assert jc is not None and jc.get(qn("w:val")) == "right"
        r_pr = s_el.find(qn("w:rPr"))
        assert r_pr is not None
        lang = r_pr.find(qn("w:lang"))
        assert lang is not None and lang.get(qn("w:bidi")) == "fa-IR"

    # Verify every paragraph and run has true OOXML RTL, right alignment, szCs, and fa-IR lang
    assert len(doc.paragraphs) >= 6
    for p in doc.paragraphs:
        p_pr = p._p.pPr
        assert p_pr is not None
        assert p_pr.find(qn("w:bidi")) is not None
        jc = p_pr.find(qn("w:jc"))
        assert jc is not None and jc.get(qn("w:val")) == "right"
        for run in p.runs:
            r_pr = run._r.rPr
            assert r_pr is not None
            assert r_pr.find(qn("w:rtl")) is not None
            assert r_pr.find(qn("w:szCs")) is not None
            r_fonts = r_pr.find(qn("w:rFonts"))
            assert r_fonts is not None and r_fonts.get(qn("w:cs")) == "Vazirmatn"
            lang = r_pr.find(qn("w:lang"))
            assert lang is not None
            assert lang.get(qn("w:val")) == "en-US"
            assert lang.get(qn("w:bidi")) == "fa-IR"

    # Heading 1 title run also carries complex-script bold (w:bCs)
    assert doc.paragraphs[0].runs[0]._r.rPr.find(qn("w:bCs")) is not None

    # Verify technical terms table has <w:bidiVisual/> and RTL cells
    assert len(doc.tables) == 1
    tbl = doc.tables[0]
    assert tbl._tbl.tblPr.find(qn("w:bidiVisual")) is not None
    for row in tbl.rows:
        for cell in row.cells:
            for cp in cell.paragraphs:
                assert cp._p.pPr.find(qn("w:bidi")) is not None
                assert cp._p.pPr.find(qn("w:jc")).get(qn("w:val")) == "right"
                for run in cp.runs:
                    assert run._r.rPr.find(qn("w:rtl")) is not None
                    assert run._r.rPr.find(qn("w:lang")).get(qn("w:bidi")) == "fa-IR"
    assert DOCX_CACHE_KIND == "summary_rtl_v2"
    out_docx.unlink()

    deck = AnkiDeckOutput(
        title_fa="تست",
        cards=[
            AnkiCard(front="سوال ۱؟", back="پاسخ ۱، کوتاه", tags=["AI Review", "exam,1"]),
            AnkiCard(front="What is BFS?", back="جستجوی سطح‌اول", tags=["algo"]),
        ],
    )
    csv_bytes = export_anki_csv(deck)
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    assert len(rows) == 2
    assert rows[0] == ["سوال ۱؟", "پاسخ ۱، کوتاه", "AI_Review exam_1"]
    assert rows[1] == ["What is BFS?", "جستجوی سطح‌اول", "algo"]


@pytest.mark.asyncio
async def test_export_handlers_ownership_cleanup_and_anki_cache(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(101, "owner", "Owner")
        await repo.upsert_user(202, "attacker", "Attacker")
        tid = await repo.save_transcript(
            audio_sha256="sha_exp",
            scope_owner_id=101,
            canonical_url_hash=None,
            source_domain="upload",
            title="Export Class",
            duration_sec=120.0,
            detected_lang="fa",
            lang_confidence=0.9,
            asr_backend="tinyasr-cli",
            asr_model="en-fa.tzf",
            plain_text="متن نمونه کلاس",
            segments_json="[]",
            word_count=3,
            processing_ms=50,
        )
        t_row = await repo.get_transcript(tid)
        key = compute_l2_cache_key(t_row["transcript_sha256"], "v1", "key_points", "fa")
        await repo.save_artifact(
            cache_key=key,
            transcript_id=tid,
            task_mode="key_points",
            prompt_version="v1",
            target_lang="fa",
            provider="mock",
            model_id="mock-1",
            content_md="# خلاصه",
            content_json='{"title_fa":"Export Class","executive_summary_fa":"خلاصه","sections":[]}',
        )
        jid = await repo.create_job(101, 101, "upload", "telegram_upload", None, "c.mp3")
        await repo.update_job_state(jid, "COMPLETED", transcript_id=tid)

        tmp_export = tmp_path / "exports"
        settings = SimpleNamespace(
            tmp_dir=tmp_export,
            resolved_export_cache_dir=tmp_export / "cache",
        )
        router = LLMRouter([MockLLMProvider()])
        spy_anki = AsyncMock(wraps=router.generate_anki_cards)
        router.generate_anki_cards = spy_anki

        # Cross-user denial on both export callbacks
        for bad in (f"export:docx:{jid}", f"export:anki:{jid}"):
            cb_bad = _make_callback(202, bad)
            await handle_export_callback(cb_bad, repo, router, settings)
            cb_bad.answer.assert_awaited_once_with("دسترسی مجاز نیست.", show_alert=True)
            cb_bad.message.answer_document.assert_not_awaited()

        # DOCX export sends file, writes to versioned RTL cache key, and cleans up temp file
        cb_doc = _make_callback(101, f"export:docx:{jid}")
        await handle_export_callback(cb_doc, repo, router, settings)
        cb_doc.message.answer_document.assert_awaited_once()
        assert list(tmp_export.glob("*.docx")) == []
        # Verify stale legacy LTR cache key ("summary") is bypassed by new DOCX_CACHE_KIND
        stale_path = tmp_export / "cache" / "u_101" / f"job_{jid}_summary.docx"
        new_path = tmp_export / "cache" / "u_101" / f"job_{jid}_{DOCX_CACHE_KIND}.docx"
        assert new_path.is_file()
        assert not stale_path.exists()

        # Anki export caches in study_artifacts (miss -> hit)
        cb_a1 = _make_callback(101, f"export:anki:{jid}")
        await handle_export_callback(cb_a1, repo, router, settings)
        assert spy_anki.await_count == 1
        cb_a2 = _make_callback(101, f"export:anki:{jid}")
        await handle_export_callback(cb_a2, repo, router, settings)
        assert spy_anki.await_count == 1

        assert parse_export_callback("export:docx:12").fmt == "docx"
        assert parse_export_callback("export:pdf:12") is None
    finally:
        await repo.close()
