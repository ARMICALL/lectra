"""Unit tests for media ingestion error classification and YouTube rejection."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from lectra.bot.handlers.ingest import handle_text_url
from lectra.ingestion.ytdlp_resolver import classify_ytdlp_error


def test_classifies_lms_auth_errors_without_leaking_tokens():
    err = classify_ytdlp_error(
        "https://sima.ut.ac.ir/class?token=SECRET",
        "ERROR: [generic] Unable to download webpage: HTTP Error 401: Unauthorized",
    )
    assert err.code == "LMS_AUTH_REQUIRED"
    assert "SECRET" not in err.message


def test_classifies_aparat_extractor_breakage():
    err = classify_ytdlp_error(
        "https://www.aparat.com/v/abc123",
        "ERROR: [Aparat] abc123: Unable to extract og:title; please report this issue",
    )
    assert err.code == "APARAT_EXTRACTOR_BROKEN"


def test_classifies_html_login_redirect():
    err = classify_ytdlp_error(
        "https://lms.uni.ac.ir/recording/12",
        "ERROR: Unsupported URL / text/html login page",
    )
    assert err.code == "LMS_AUTH_REQUIRED"


def test_classifies_live_and_size_and_duration_errors():
    assert (
        classify_ytdlp_error("https://cdn.example.com/live.m3u8", "does not pass filter !is_live").code
        == "LIVE_STREAM_UNSUPPORTED"
    )
    assert (
        classify_ytdlp_error("https://cdn.example.com/big.mp4", "File is larger than max-filesize").code
        == "TOO_LARGE_URL"
    )
    assert (
        classify_ytdlp_error("https://cdn.example.com/long.mp4", "duration <= 9000").code
        == "TOO_LONG"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "yt_url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
    ],
)
async def test_ingest_rejects_youtube_politely_with_main_menu_button(yt_url: str):
    msg = MagicMock()
    msg.from_user = MagicMock()
    msg.from_user.id = 42
    msg.text = yt_url
    msg.answer = AsyncMock()

    repo = MagicMock()
    repo.create_job = AsyncMock()
    repo.try_reserve_quota = AsyncMock()
    queue = MagicMock()
    cooldown = MagicMock()

    await handle_text_url(msg, repo, queue, cooldown)

    repo.create_job.assert_not_awaited()
    repo.try_reserve_quota.assert_not_awaited()
    queue.enqueue.assert_not_called()

    msg.answer.assert_awaited_once()
    sent_text = msg.answer.await_args.args[0]
    sent_kb = msg.answer.await_args.kwargs["reply_markup"]
    assert "پشتیبانی نمی‌شوند" in sent_text
    assert sent_kb is not None
    assert sent_kb.inline_keyboard[0][0].callback_data == "menu:home"
