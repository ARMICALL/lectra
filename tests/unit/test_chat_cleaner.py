"""Unit & integration tests for Clean Chat / Single-Message Hub and persistent sweeper."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Message

from lectra.bot.chat_cleaner import (
    auto_delete_caption_note,
    cleanup_chat,
    compute_delete_at,
    dismiss_message,
    replace_panel,
    safe_delete_messages,
    sweep_due_messages,
    track_message,
)
from lectra.bot.keyboards import (
    append_close_button,
    build_close_keyboard,
    parse_chat_callback,
)
from lectra.bot.menu_handlers import handle_chat_callback
from lectra.bot.menu_keyboards import build_chat_settings_keyboard, build_main_menu_keyboard
from lectra.db.repository import Repository


def _make_bot_mock(next_id_start: int = 100) -> MagicMock:
    bot = MagicMock()
    counter = [next_id_start]

    async def _send_message(**kwargs):
        mid = counter[0]
        counter[0] += 1
        return SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=kwargs["chat_id"]))

    bot.send_message = AsyncMock(side_effect=_send_message)
    bot.delete_message = AsyncMock()
    return bot


def _make_cb(user_id: int, data: str, *, message_id: int = 50, chat_id: int | None = None) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.answer = AsyncMock()
    msg = MagicMock(spec=Message)
    msg.message_id = message_id
    msg.chat = MagicMock()
    msg.chat.id = user_id if chat_id is None else chat_id
    msg.edit_text = AsyncMock()
    msg.answer = AsyncMock()
    cb.message = msg
    return cb


def test_chat_callbacks_and_close_buttons_under_64_bytes():
    for markup in (
        build_main_menu_keyboard(),
        build_chat_settings_keyboard("smart"),
        build_close_keyboard(),
        build_close_keyboard(9999999),
        append_close_button(None),
    ):
        for row in markup.inline_keyboard:
            for btn in row:
                if btn.web_app is not None:
                    continue
                assert btn.callback_data is not None
                assert len(btn.callback_data.encode("utf-8")) <= 64

    assert parse_chat_callback("chat:clean").action == "clean"
    assert parse_chat_callback("chat:settings").action == "settings"
    assert parse_chat_callback("chat:mode:auto_1m").mode == "auto_1m"
    assert parse_chat_callback("chat:mode:auto_5m").mode == "auto_5m"
    assert parse_chat_callback("chat:mode:manual").mode == "manual"
    assert parse_chat_callback("chat:mode:smart").mode == "smart"
    assert parse_chat_callback("msg:close").action == "close"
    assert parse_chat_callback("msg:close").message_id is None
    assert parse_chat_callback("msg:close:42").message_id == 42
    assert parse_chat_callback("chat:mode:invalid") is None
    assert parse_chat_callback("msg:close:abc") is None

    assert "۱ دقیقه" in auto_delete_caption_note("auto_1m")
    assert "۵ دقیقه" in auto_delete_caption_note("auto_5m")
    assert "دقیقه" not in auto_delete_caption_note("smart")
    assert "دقیقه" not in auto_delete_caption_note("manual")
    assert compute_delete_at("smart") is None
    assert compute_delete_at("manual") is None
    assert compute_delete_at("auto_1m") is not None


@pytest.mark.asyncio
async def test_legacy_migration_adds_clean_chat_mode(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE users (
            telegram_id         INTEGER PRIMARY KEY,
            username            TEXT,
            first_name          TEXT,
            role                TEXT NOT NULL DEFAULT 'user',
            weekly_quota_limit  INTEGER NOT NULL DEFAULT 3,
            weekly_used         INTEGER NOT NULL DEFAULT 0,
            quota_window_start  TEXT NOT NULL,
            is_banned           INTEGER NOT NULL DEFAULT 0,
            created_at          TEXT NOT NULL,
            last_seen_at        TEXT NOT NULL
        );
        INSERT INTO users VALUES (1, 'ali', 'Ali', 'user', 3, 0, '2026-01-01T00:00:00+00:00', 0, '2026-01-01', '2026-01-01');
        """
    )
    conn.commit()
    conn.close()

    repo = Repository(db_path)
    await repo.init()
    try:
        assert await repo.get_clean_chat_mode(1) == "smart"
        assert await repo.set_clean_chat_mode(1, "auto_5m") == "auto_5m"
        assert await repo.get_clean_chat_mode(1) == "auto_5m"
        with pytest.raises(ValueError):
            await repo.set_clean_chat_mode(1, "bogus")
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_safe_delete_messages_handles_already_deleted_48h_and_forbidden():
    bot = MagicMock()
    err_not_found = TelegramBadRequest(method=MagicMock(), message="Bad Request: message to delete not found")
    err_too_old = TelegramBadRequest(method=MagicMock(), message="Bad Request: message can't be deleted for everyone")
    err_forbidden = TelegramForbiddenError(method=MagicMock(), message="Forbidden: bot was blocked")

    bot.delete_message = AsyncMock(side_effect=[None, err_not_found, err_too_old, err_forbidden, None])
    deleted = await safe_delete_messages(bot, 10, [1, 2, 3, 4, 5])
    # Only msg 1 succeeded; msg 4 triggered break on Forbidden without crashing
    assert deleted == 1


@pytest.mark.asyncio
async def test_sweeper_persists_across_restart_and_preserves_lectures(tmp_path: Path):
    db_path = tmp_path / "lectra.db"
    t0 = datetime(2026, 12, 30, 10, 0, 0, tzinfo=UTC)

    # Instance 1: creates lecture, sets auto_1m, schedules tracked artifact
    repo1 = Repository(db_path)
    await repo1.init()
    await repo1.upsert_user(10, "student", "Student")
    await repo1.set_clean_chat_mode(10, "auto_1m")
    tid = await repo1.save_transcript(
        audio_sha256="sha_keep",
        scope_owner_id=10,
        canonical_url_hash=None,
        source_domain="upload",
        title="Keep Me",
        duration_sec=120.0,
        detected_lang="fa",
        lang_confidence=0.9,
        asr_backend="groq",
        asr_model="whisper-large-v3-turbo",
        plain_text="متن محفوظ",
        segments_json="[]",
        word_count=2,
        processing_ms=10,
    )
    jid = await repo1.create_job(10, 10, "upload", "telegram_upload", None, "a.mp3")
    await repo1.update_job_state(jid, "COMPLETED", transcript_id=tid)

    await repo1.track_message(
        user_id=10,
        chat_id=10,
        message_id=701,
        role="artifact",
        delete_at=compute_delete_at("auto_1m", now=t0),
    )
    await repo1.track_message(
        user_id=10,
        chat_id=10,
        message_id=702,
        role="artifact",
        delete_at=compute_delete_at("auto_5m", now=t0),
    )
    await repo1.close()

    # Instance 2 (simulating Docker restart): sweeps due message at t0 + 90s
    repo2 = Repository(db_path)
    await repo2.init()
    bot = _make_bot_mock()
    try:
        swept = await sweep_due_messages(bot, repo2, now=t0 + timedelta(seconds=90))
        assert swept == 1
        bot.delete_message.assert_awaited_once_with(chat_id=10, message_id=701)
        assert await repo2.get_tracked_message(10, 701) is None
        assert await repo2.get_tracked_message(10, 702) is not None

        # Cleanup all ephemeral messages -> DB lecture remains 100% intact!
        await cleanup_chat(bot, repo2, 10, 10)
        assert await repo2.get_tracked_message(10, 702) is None
        assert await repo2.get_job(jid) is not None
        assert await repo2.get_transcript(tid) is not None
    finally:
        await repo2.close()


@pytest.mark.asyncio
async def test_single_panel_replace_and_ownership_checks(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    bot = _make_bot_mock(next_id_start=500)
    try:
        await repo.upsert_user(1, "alice", "Alice")
        await repo.upsert_user(2, "bob", "Bob")

        # Track an old panel + status + artifact for Alice
        await track_message(repo, 1, 1, 10, "panel")
        await track_message(repo, 1, 1, 11, "status")
        await track_message(repo, 1, 1, 12, "artifact")

        # Replacing panel deletes old panel (10) & status (11), keeps artifact (12) when clear_ephemeral=False
        new_msg = await replace_panel(
            bot, repo, 1, 1, "جدید", build_main_menu_keyboard(), clear_status=True, clear_ephemeral=False
        )
        assert new_msg.message_id == 500
        deleted_ids = [c.kwargs["message_id"] for c in bot.delete_message.await_args_list]
        assert deleted_ids == [10, 11]
        assert await repo.get_tracked_message(1, 12) is not None
        assert await repo.get_tracked_message(1, 500) is not None

        # Bob MUST NOT dismiss Alice's message
        assert await dismiss_message(bot, repo, user_id=2, chat_id=1, message_id=12) is False
        assert await repo.get_tracked_message(1, 12) is not None

        # Callback handler ownership check on msg:close
        cb_bad = _make_cb(2, "msg:close:12", message_id=12, chat_id=1)
        await handle_chat_callback(cb_bad, bot, repo)
        cb_bad.answer.assert_awaited_once_with("دسترسی مجاز نیست.", show_alert=True)

        # Settings & mode toggle update DB cleanly
        cb_mode = _make_cb(1, "chat:mode:auto_5m", message_id=500, chat_id=1)
        await handle_chat_callback(cb_mode, bot, repo)
        assert await repo.get_clean_chat_mode(1) == "auto_5m"

        # One-tap chat:clean wipes ephemeral messages and posts fresh single Main Menu panel
        bot.delete_message.reset_mock()
        cb_clean = _make_cb(1, "chat:clean", message_id=500, chat_id=1)
        await handle_chat_callback(cb_clean, bot, repo)
        cleaned_ids = {c.kwargs["message_id"] for c in bot.delete_message.await_args_list}
        assert {12, 500}.issubset(cleaned_ids)
        assert await repo.get_tracked_message(1, 12) is None
        assert await repo.get_tracked_message(1, 500) is None
        assert await repo.get_tracked_message(1, 501) is not None
    finally:
        await repo.close()
