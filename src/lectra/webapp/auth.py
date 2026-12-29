"""Telegram Mini App initData HMAC-SHA256 verification."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl

_MAX_FUTURE_SKEW_SEC = 300


class InitDataAuthError(ValueError):
    """Raised when Telegram X-Telegram-Init-Data is missing, invalid, or expired."""


@dataclass(frozen=True)
class TelegramWebAppUser:
    id: int
    first_name: str
    username: str | None = None


def verify_telegram_init_data(
    init_data: str | None,
    bot_token: str,
    *,
    max_age_sec: int = 86400,
    now_ts: int | None = None,
) -> TelegramWebAppUser:
    """Validates Telegram WebApp initData using official HMAC-SHA256 verification."""
    if not bot_token or not bot_token.strip():
        raise InitDataAuthError("Bot token is not configured")
    if not init_data or not init_data.strip():
        raise InitDataAuthError("Missing initData")

    pairs = parse_qsl(init_data.strip(), keep_blank_values=True)
    if not pairs:
        raise InitDataAuthError("Empty initData")

    seen: dict[str, str] = {}
    for key, val in pairs:
        if key in seen:
            raise InitDataAuthError("Duplicate key in initData")
        seen[key] = val

    provided_hash = seen.pop("hash", "").strip().lower()
    if not provided_hash or len(provided_hash) != 64:
        raise InitDataAuthError("Invalid hash")

    auth_date_raw = seen.get("auth_date", "")
    try:
        auth_date = int(auth_date_raw)
    except ValueError as exc:
        raise InitDataAuthError("Invalid auth_date") from exc

    now = int(time.time()) if now_ts is None else int(now_ts)
    if now - auth_date > max_age_sec:
        raise InitDataAuthError("Expired initData")
    if auth_date - now > _MAX_FUTURE_SKEW_SEC:
        raise InitDataAuthError("Future auth_date")

    data_check_string = "\n".join(f"{k}={seen[k]}" for k in sorted(seen))
    secret_key = hmac.new(
        b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
    ).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_hash, provided_hash):
        raise InitDataAuthError("Signature mismatch")

    user_raw = seen.get("user")
    if not user_raw:
        raise InitDataAuthError("Missing user payload")
    try:
        user_obj = json.loads(user_raw)
    except json.JSONDecodeError as exc:
        raise InitDataAuthError("Malformed user JSON") from exc

    if not isinstance(user_obj, dict):
        raise InitDataAuthError("Invalid user object")
    uid = user_obj.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        raise InitDataAuthError("Invalid user id")

    first_name = str(user_obj.get("first_name") or "").strip()[:100] or "دانشجو"
    username_raw = user_obj.get("username")
    username = str(username_raw).strip()[:64] if username_raw else None
    return TelegramWebAppUser(id=uid, first_name=first_name, username=username)
