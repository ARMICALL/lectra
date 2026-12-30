"""Unit tests for Cancel Operation -> Main Menu transition and race-condition prevention."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import Message

from lectra.bot.handlers.artifacts import handle_cancel_cb
from lectra.bot.messages_fa import MENU_HOME_TEXT
from lectra.bot.progress import ProgressEditor
from lectra.bot.search_handlers import SearchPromptStore
from lectra.bot.study_sessions import StudySessionStore
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.worker.queue import JobQueue


def _make_callback(user_id: int, data: str) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.answer = AsyncMock()
    msg = MagicMock(spec=Message)
    msg.message_id = 55
    msg.chat = MagicMock()
    msg.chat.id = user_id
    msg.edit_text = AsyncMock()
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()
    cb.message = msg
    return cb


@pytest.mark.asyncio
async def test_cancel_returns_straight_to_main_menu_and_refunds_once(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(101, "student", "Student", default_quota=3)
        ok, rem = await repo.try_reserve_quota(101)
        assert ok is True and rem == 2

        jid = await repo.create_job(
            101, 101, "url", "aparat.com", "h1", "aparat.com/v/1", quota_charged=True
        )
        await repo.update_job_state(jid, "TRANSCRIBING")

        bot = MagicMock()
        bot.edit_message_text = AsyncMock()
        pipeline = MagicMock()
        pipeline.repo = repo
        queue = JobQueue(pipeline)
        editor = ProgressEditor(
            bot=bot,
            chat_id=101,
            message_id=55,
            job_id=jid,
            min_interval_sec=0.0,
            is_cancelled=lambda: queue.is_cancelled(jid),
        )
        editors = {jid: editor}
        sessions = StudySessionStore()
        sessions.start_session(101, jid, 1, "Class")
        searches = SearchPromptStore()
        searches.arm(101)
        cfg = Settings(webapp_url="https://study.example.com")

        cb = _make_callback(101, f"c:{jid}")
        await handle_cancel_cb(
            cb,
            repo,
            queue,
            settings=cfg,
            editors=editors,
            study_sessions=sessions,
            search_prompts=searches,
        )

        # Toast & Main Menu in-place edit (including WebAppInfo button)
        cb.answer.assert_awaited_once_with("عملیات لغو شد")
        cb.message.edit_text.assert_awaited_once()
        edit_kw = cb.message.edit_text.await_args.kwargs
        assert cb.message.edit_text.await_args.args[0] == MENU_HOME_TEXT
        assert edit_kw["reply_markup"].inline_keyboard[0][0].web_app.url == "https://study.example.com"

        # Job cancelled, quota refunded ONCE, sessions cleared
        assert queue.is_cancelled(jid) is True
        assert jid not in editors
        assert sessions.get_active(101) is None
        assert searches.is_armed(101) is False
        user_after = await repo.get_user(101)
        assert int(user_after["weekly_used"]) == 0

        # Duplicate atomic cancel MUST NOT double-refund
        assert await repo.cancel_job_atomic(jid, 101) is False
        assert int((await repo.get_user(101))["weekly_used"]) == 0

        # Late worker progress update MUST be suppressed (never overwrites Main Menu)
        await editor.update("TRANSCRIBING", 90.0)
        await editor.update("FAILED", 0.0, "FETCH_FAILED")
        bot.edit_message_text.assert_not_awaited()
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_cancel_falls_back_to_delete_and_send_when_edit_fails(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(5, "u5", "U5")
        jid = await repo.create_job(5, 5, "upload", "telegram_upload", None, "a.mp3")
        queue = JobQueue(MagicMock())

        cb = _make_callback(5, f"c:{jid}")
        cb.message.edit_text.side_effect = TelegramBadRequest(
            method=EditMessageText(chat_id=5, message_id=1, text="x"),
            message="Bad Request: message can't be edited",
        )
        await handle_cancel_cb(cb, repo, queue)
        cb.message.delete.assert_awaited_once()
        cb.message.answer.assert_awaited_once()
        assert cb.message.answer.await_args.args[0] == MENU_HOME_TEXT
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_cancel_rejects_other_user(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "owner", "Owner")
        await repo.upsert_user(2, "other", "Other")
        jid = await repo.create_job(1, 1, "upload", "telegram_upload", None, "a.mp3")
        queue = JobQueue(MagicMock())

        cb = _make_callback(2, f"c:{jid}")
        await handle_cancel_cb(cb, repo, queue)
        cb.answer.assert_awaited_once_with("دسترسی مجاز نیست.", show_alert=True)
        assert queue.is_cancelled(jid) is False
        cb.message.edit_text.assert_not_awaited()
    finally:
        await repo.close()


def test_render_progress_text_appends_wait_notice_on_active_stages_only():
    from lectra.bot.messages_fa import PROGRESS_WAIT_NOTICE, render_progress_text

    for state in ("QUEUED", "PROCESSING_LLM"):
        txt = render_progress_text(state)
        assert PROGRESS_WAIT_NOTICE in txt

    for state in ("RESOLVING", "NORMALIZING", "TRANSCRIBING"):
        txt = render_progress_text(state, pct=45.0)
        lines = txt.splitlines()
        assert "45%" in lines[1]
        assert lines[-1] == PROGRESS_WAIT_NOTICE

    shared = render_progress_text("TRANSCRIBING", pct=40.0, detail="waiting_shared")
    assert "40%" in shared
    assert "پردازش هم‌زمان" in shared
    assert shared.endswith(PROGRESS_WAIT_NOTICE)

    for terminal in ("COMPLETED", "FAILED", "CANCELLED"):
        assert PROGRESS_WAIT_NOTICE not in render_progress_text(terminal, pct=100.0)
