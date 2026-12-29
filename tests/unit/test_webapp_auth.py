"""Unit tests for Telegram Mini App initData HMAC-SHA256 verification and WebApp buttons."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest

from lectra.bot.menu_keyboards import (
    build_job_detail_keyboard,
    build_lecture_webapp_url,
    build_main_menu_keyboard,
)
from lectra.config import Settings
from lectra.webapp.auth import InitDataAuthError, verify_telegram_init_data

BOT_TOKEN = "123456:TEST_TOKEN_ABCDEF"


def make_signed_init_data(
    user_id: int = 42,
    *,
    first_name: str = "علی",
    username: str = "ali_test",
    auth_date: int | None = None,
    bot_token: str = BOT_TOKEN,
) -> str:
    ts = int(time.time()) if auth_date is None else auth_date
    params = {
        "auth_date": str(ts),
        "query_id": "AAEAAAE",
        "user": json.dumps({"id": user_id, "first_name": first_name, "username": username}),
    }
    data_check = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    params["hash"] = sig
    return urlencode(params)


def test_verify_init_data_accepts_valid_payload():
    now = int(time.time())
    raw = make_signed_init_data(777, first_name="مریم", username="maryam", auth_date=now)
    user = verify_telegram_init_data(raw, BOT_TOKEN, now_ts=now)
    assert user.id == 777
    assert user.first_name == "مریم"
    assert user.username == "maryam"


@pytest.mark.parametrize("bad", [None, "", "   ", "hash=abc"])
def test_verify_init_data_rejects_missing_or_incomplete(bad: str | None):
    with pytest.raises(InitDataAuthError):
        verify_telegram_init_data(bad, BOT_TOKEN)


def test_verify_init_data_rejects_empty_token_tampered_duplicate_and_expired():
    now = 1_800_000_000
    valid = make_signed_init_data(10, auth_date=now)

    # Empty bot token fails closed
    with pytest.raises(InitDataAuthError):
        verify_telegram_init_data(valid, "", now_ts=now)

    # Wrong bot token / signature mismatch
    with pytest.raises(InitDataAuthError):
        verify_telegram_init_data(valid, "999:OTHER_TOKEN", now_ts=now)

    # Tampered user field breaks HMAC
    tampered = valid.replace("10", "11", 1)
    with pytest.raises(InitDataAuthError):
        verify_telegram_init_data(tampered, BOT_TOKEN, now_ts=now)

    # Duplicate key rejected
    with pytest.raises(InitDataAuthError):
        verify_telegram_init_data(valid + "&auth_date=" + str(now), BOT_TOKEN, now_ts=now)

    # Expired (> 24h)
    expired = make_signed_init_data(10, auth_date=now - 86401)
    with pytest.raises(InitDataAuthError):
        verify_telegram_init_data(expired, BOT_TOKEN, now_ts=now)

    # Implausibly far in the future (> 300s)
    future = make_signed_init_data(10, auth_date=now + 600)
    with pytest.raises(InitDataAuthError):
        verify_telegram_init_data(future, BOT_TOKEN, now_ts=now)


def test_webapp_url_sanitization_and_deeplink_buttons():
    assert Settings(webapp_url="").safe_webapp_url == ""
    assert Settings(webapp_url="http://insecure.example.com").safe_webapp_url == ""
    assert Settings(webapp_url="https://user:pass@evil.example.com").safe_webapp_url == ""
    assert Settings(webapp_url="https://study.example.com/").safe_webapp_url == "https://study.example.com/"

    assert build_lecture_webapp_url("https://study.example.com", 55) == "https://study.example.com?job=55"
    assert (
        build_lecture_webapp_url("https://study.example.com/?v=2", 55)
        == "https://study.example.com/?v=2&job=55"
    )

    kb_no_url = build_main_menu_keyboard()
    assert not any(b.web_app for row in kb_no_url.inline_keyboard for b in row)

    kb_with_url = build_main_menu_keyboard(webapp_url="https://study.example.com")
    assert kb_with_url.inline_keyboard[0][0].web_app.url == "https://study.example.com"

    detail_kb = build_job_detail_keyboard(99, 0, "en", True, webapp_url="https://study.example.com")
    assert detail_kb.inline_keyboard[0][0].web_app.url == "https://study.example.com?job=99"
