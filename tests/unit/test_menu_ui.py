"""Unit tests for Lectra's interactive Persian Telegram menu UI."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import MenuButtonCommands, Message

from lectra.__main__ import BOT_COMMANDS, register_bot_commands, register_chat_menu_button
from lectra.bot.keyboards import parse_chat_callback
from lectra.bot.menu_handlers import (
    build_history_view,
    handle_menu_callback,
    safe_edit_menu,
)
from lectra.bot.menu_keyboards import (
    build_back_home_keyboard,
    build_guide_keyboard,
    build_history_keyboard,
    build_job_detail_keyboard,
    build_main_menu_keyboard,
    build_new_menu_keyboard,
    build_new_step2_keyboard,
    build_quota_keyboard,
    build_summary_back_keyboard,
    parse_menu_callback,
)
from lectra.bot.messages_fa import (
    format_short_date,
    render_history_text,
    render_job_detail_text,
    render_quota_bar,
    safe_job_title,
)
from lectra.db.repository import Repository, compute_l2_cache_key
from lectra.security.rate_limit import format_quota_reset_fa


def _all_buttons(markup):
    return [btn for row in markup.inline_keyboard for btn in row]


def _make_callback(user_id: int, data: str, message: object | None = None) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.answer = AsyncMock()
    if message is None:
        msg = MagicMock(spec=Message)
        msg.message_id = 42
        msg.chat = MagicMock()
        msg.chat.id = user_id
        msg.edit_text = AsyncMock()
        cb.message = msg
    else:
        cb.message = message
    return cb


def test_all_menu_keyboards_stay_under_64_bytes_and_parse():
    sample_items = [
        {"id": 9999999, "title": "جلسه اول یادگیری ماشین", "finished_at": "2026-12-20T10:00:00+00:00"},
        {"id": 12, "title": None, "source_label": "aparat.com/v/xyz", "created_at": "2026-12-21T10:00:00+00:00"},
    ]
    keyboards = [
        build_main_menu_keyboard(),
        build_new_menu_keyboard(),
        build_new_step2_keyboard(),
        build_quota_keyboard(),
        build_history_keyboard(sample_items, page=1, total_pages=3),
        build_guide_keyboard(1),
        build_guide_keyboard(2),
        build_guide_keyboard(3),
        build_back_home_keyboard(),
    ]
    for kb in keyboards:
        for btn in _all_buttons(kb):
            assert btn.callback_data is not None
            raw = btn.callback_data.encode("utf-8")
            assert len(raw) <= 64, f"callback_data exceeds 64B: {btn.callback_data}"
            assert (
                parse_menu_callback(btn.callback_data) is not None
                or parse_chat_callback(btn.callback_data) is not None
            ), f"Failed to parse {btn.callback_data}"

    # Job detail & summary back reuse a:<id>:... and r:<id>:llm callbacks alongside menu:*
    for kb in (
        build_job_detail_keyboard(9999999, page=12, detected_lang="en", has_llm=True),
        build_job_detail_keyboard(42, page=0, detected_lang="fa", has_llm=False),
        build_summary_back_keyboard(9999999, page=12, detected_lang="en", has_llm=True),
    ):
        for btn in _all_buttons(kb):
            assert btn.callback_data is not None
            assert len(btn.callback_data.encode("utf-8")) <= 64


@pytest.mark.parametrize(
    "bad_cb",
    [
        None,
        "",
        "menu:",
        "menu:unknown",
        "menu:new:ftp",
        "menu:history:-1",
        "menu:history:abc",
        "menu:history:0:extra",
        "menu:job:abc:0",
        "menu:job:1:-2",
        "menu:job:1",
        "menu:sum:1:2:3",
        "menu:guide:0",
        "menu:guide:4",
        "menu:guide:one",
        "menu:" + "x" * 70,
    ],
)
def test_parse_menu_callback_rejects_malformed_inputs(bad_cb: str | None):
    assert parse_menu_callback(bad_cb) is None


def test_quota_progress_bar_and_reset_countdown():
    assert render_quota_bar(0, 3) == "⬜⬜⬜⬜⬜"
    assert render_quota_bar(1, 5) == "🟩⬜⬜⬜⬜"
    assert render_quota_bar(3, 5) == "🟩🟩🟩⬜⬜"
    assert render_quota_bar(3, 3) == "🟩🟩🟩🟩🟩"
    assert render_quota_bar(5, 3) == "🟩🟩🟩🟩🟩"
    assert render_quota_bar(0, 0) == "⬜⬜⬜⬜⬜"
    assert render_quota_bar(1, 20) == "🟩⬜⬜⬜⬜"

    # Wednesday 2026-12-30 12:00 UTC -> next Monday 2027-01-04 00:00 UTC (4d 12h)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    assert format_quota_reset_fa(now) == "4 روز و 12 ساعت دیگر"


def test_html_escaping_and_title_sanitization():
    evil = '<script>alert(1)</script> & "test"\n\tline2'
    cleaned = safe_job_title(evil, None, job_id=7, max_len=120)
    assert "\n" not in cleaned and "\t" not in cleaned

    history_html = render_history_text(
        [{"id": 7, "title": evil, "finished_at": "2026-12-25T09:00:00+00:00", "duration_sec": 300}],
        page=0,
        total_pages=1,
        total_count=1,
    )
    assert "<script>" not in history_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in history_html
    assert "&amp;" in history_html
    assert "&quot;test&quot;" in history_html

    detail_html = render_job_detail_text(
        {
            "id": 7,
            "title": evil,
            "source_type": "url",
            "finished_at": "2026-12-25T09:00:00+00:00",
            "duration_sec": 300,
            "detected_lang": "en<b>",
            "word_count": 120,
            "has_llm": True,
        }
    )
    assert "<script>" not in detail_html
    assert "en&lt;b&gt;" in detail_html
    assert format_short_date("bad-date") == "—"
    assert format_short_date("2026-12-25T09:00:00+00:00") == "2026/12/25"


@pytest.mark.asyncio
async def test_cross_user_ownership_rejected_on_job_and_summary(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(101, "owner", "Owner")
        await repo.upsert_user(202, "attacker", "Attacker")
        tid = await repo.save_transcript(
            audio_sha256="sha_secret",
            scope_owner_id=101,
            canonical_url_hash=None,
            source_domain="upload",
            title="Secret Class",
            duration_sec=180.0,
            detected_lang="fa",
            lang_confidence=0.95,
            asr_backend="tinyasr-cli",
            asr_model="en-fa.tzf",
            plain_text="متن محرمانه",
            segments_json="[]",
            word_count=2,
            processing_ms=100,
        )
        t_row = await repo.get_transcript(tid)
        key = compute_l2_cache_key(t_row["transcript_sha256"], "v1.0.0", "key_points", "fa")
        await repo.save_artifact(
            cache_key=key,
            transcript_id=tid,
            task_mode="key_points",
            prompt_version="v1.0.0",
            target_lang="fa",
            provider="mock",
            model_id="mock-1",
            content_md="# خلاصه محرمانه",
            content_json='{"title_fa": "Secret Class", "summary_fa": "محرمانه", "key_points": []}',
        )
        job_id = await repo.create_job(
            user_id=101,
            chat_id=101,
            source_type="upload",
            source_domain="telegram_upload",
            canonical_url_hash=None,
            source_label="secret.mp3",
        )
        await repo.update_job_state(job_id, "COMPLETED", transcript_id=tid)

        # Attacker attempts to tamper with job_id for both detail and summary callbacks
        for tampered in (f"menu:job:{job_id}:0", f"menu:sum:{job_id}:0"):
            cb = _make_callback(202, tampered)
            await handle_menu_callback(cb, repo)
            cb.answer.assert_awaited_once_with("دسترسی مجاز نیست.", show_alert=True)
            cb.message.edit_text.assert_not_awaited()

        # Legitimate owner CAN open both detail card and summary
        owner_job_cb = _make_callback(101, f"menu:job:{job_id}:0")
        await handle_menu_callback(owner_job_cb, repo)
        owner_job_cb.message.edit_text.assert_awaited_once()
        owner_job_cb.answer.assert_awaited_once()

        owner_sum_cb = _make_callback(101, f"menu:sum:{job_id}:0")
        await handle_menu_callback(owner_sum_cb, repo)
        owner_sum_cb.message.edit_text.assert_awaited_once()
        owner_sum_cb.answer.assert_awaited_once()
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_history_pagination_clamps_out_of_range_page(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(500, "student", "Student")
        for i in range(12):
            jid = await repo.create_job(
                user_id=500,
                chat_id=500,
                source_type="url",
                source_domain="aparat.com",
                canonical_url_hash=f"h{i}",
                source_label=f"Lecture {i}",
            )
            await repo.update_job_state(jid, "COMPLETED")

        text_p0, kb_p0 = await build_history_view(repo, 500, 0)
        assert "(1/3)" in text_p0
        cbs_p0 = [b.callback_data for b in _all_buttons(kb_p0)]
        assert "menu:history:1" in cbs_p0
        assert "menu:history:-1" not in cbs_p0

        # Out-of-range page 99 clamps cleanly to last page (3/3) with 2 remaining items
        text_last, kb_last = await build_history_view(repo, 500, 99)
        assert "(3/3)" in text_last
        job_btns = [b for b in _all_buttons(kb_last) if b.callback_data.startswith("menu:job:")]
        assert len(job_btns) == 2
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_safe_edit_menu_ignores_not_modified_and_reraises_other_errors():
    cb_same = _make_callback(1, "menu:home")
    cb_same.message.edit_text.side_effect = TelegramBadRequest(
        method=EditMessageText(chat_id=1, message_id=1, text="x"),
        message="Bad Request: message is not modified: specified new message content",
    )
    await safe_edit_menu(cb_same, "x", build_back_home_keyboard())

    cb_other = _make_callback(1, "menu:home")
    cb_other.message.edit_text.side_effect = TelegramBadRequest(
        method=EditMessageText(chat_id=1, message_id=1, text="x"),
        message="Bad Request: can't parse entities",
    )
    with pytest.raises(TelegramBadRequest):
        await safe_edit_menu(cb_other, "x", build_back_home_keyboard())


@pytest.mark.asyncio
async def test_register_bot_commands_registers_persian_commands():
    bot = MagicMock()
    bot.set_my_commands = AsyncMock()
    await register_bot_commands(bot)
    bot.set_my_commands.assert_awaited_once()
    registered = bot.set_my_commands.await_args.args[0]
    names = [cmd.command for cmd in registered]
    assert names == ["start", "menu", "search", "quota", "history", "help"]
    assert registered == list(BOT_COMMANDS)
    for cmd in registered:
        assert cmd.description.strip()


@pytest.mark.asyncio
async def test_register_chat_menu_button_resets_to_commands_icon():
    bot = MagicMock()
    bot.set_chat_menu_button = AsyncMock()
    await register_chat_menu_button(bot)
    bot.set_chat_menu_button.assert_awaited_once()
    menu_btn = bot.set_chat_menu_button.await_args.kwargs["menu_button"]
    assert isinstance(menu_btn, MenuButtonCommands)
