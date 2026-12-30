"""Reusable Telegram chat-hygiene helpers, single-panel hub, and persistent auto-delete sweeper."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardMarkup, Message

from lectra.db.repository import Repository

logger = logging.getLogger(__name__)

AUTO_DELETE_SECONDS: dict[str, int] = {
    "auto_1m": 60,
    "auto_5m": 300,
}

EPHEMERAL_ROLES: tuple[str, ...] = ("panel", "status", "artifact", "qa", "user_input")
ARTIFACT_ROLES: tuple[str, ...] = ("artifact", "qa")

_IGNORBABLE_DELETE_ERRORS = (
    "message to delete not found",
    "message can't be deleted",
    "message identifier is not specified",
    "message_id_invalid",
)


def compute_delete_at(mode: str, *, now: datetime | None = None) -> str | None:
    """Returns a UTC ISO timestamp for auto-delete modes, or None for smart/manual."""
    seconds = AUTO_DELETE_SECONDS.get((mode or "").strip().lower())
    if seconds is None:
        return None
    base = now if now is not None else datetime.now(UTC)
    return (base + timedelta(seconds=seconds)).isoformat()


def auto_delete_caption_note(mode: str) -> str:
    """Concise Persian reminder for PDF/Word captions about History safety & optional auto-delete."""
    base = "📚 در «تاریخچه جزوه‌ها» ذخیره شده است"
    m = (mode or "smart").strip().lower()
    if m == "auto_1m":
        return f"{base} · حذف خودکار از چت پس از ۱ دقیقه."
    if m == "auto_5m":
        return f"{base} · حذف خودکار از چت پس از ۵ دقیقه."
    return f"{base}."


async def safe_delete_messages(
    bot: Bot,
    chat_id: int,
    message_ids: Iterable[int],
) -> int:
    """Deletes Telegram messages safely, ignoring already-deleted and >48h restriction errors."""
    unique_ids = list(dict.fromkeys(int(mid) for mid in message_ids if mid and int(mid) > 0))
    if not unique_ids:
        return 0

    deleted = 0
    for mid in unique_ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
            deleted += 1
        except TelegramRetryAfter as exc:
            wait = min(3.0, max(0.2, float(exc.retry_after)))
            await asyncio.sleep(wait)
            try:
                await bot.delete_message(chat_id=chat_id, message_id=mid)
                deleted += 1
            except Exception:  # noqa: BLE001 - best-effort hygiene
                logger.debug("Retry delete skipped chat=%s msg=%s", chat_id, mid)
        except TelegramBadRequest as exc:
            low = str(exc).lower()
            if any(tok in low for tok in _IGNORBABLE_DELETE_ERRORS):
                logger.debug("Message already gone or undeletable chat=%s msg=%s", chat_id, mid)
            else:
                logger.debug("TelegramBadRequest deleting chat=%s msg=%s: %s", chat_id, mid, exc)
        except TelegramForbiddenError:
            logger.debug("Bot forbidden from deleting in chat=%s", chat_id)
            break
        except Exception:  # noqa: BLE001 - hygiene must never crash handlers
            logger.debug("Unexpected error deleting chat=%s msg=%s", chat_id, mid)
    return deleted


async def track_message(
    repo: Repository,
    user_id: int,
    chat_id: int,
    message_id: int,
    role: str,
    *,
    mode: str | None = None,
    apply_auto_timer: bool = False,
) -> None:
    """Persists a tracked message in SQLite, optionally setting delete_at from clean_chat_mode."""
    delete_at: str | None = None
    if apply_auto_timer:
        effective_mode = mode if mode is not None else await repo.get_clean_chat_mode(user_id)
        delete_at = compute_delete_at(effective_mode)
    await repo.track_message(
        user_id=user_id,
        chat_id=chat_id,
        message_id=message_id,
        role=role,
        delete_at=delete_at,
    )


async def clear_by_role(
    bot: Bot,
    repo: Repository,
    user_id: int,
    chat_id: int,
    roles: Sequence[str],
    *,
    exclude_message_ids: Iterable[int] = (),
) -> int:
    """Deletes all tracked messages matching roles for this user/chat and clears their DB rows."""
    excluded = {int(x) for x in exclude_message_ids}
    ids = [
        mid
        for mid in await repo.list_tracked_message_ids(user_id, chat_id, roles=roles)
        if mid not in excluded
    ]
    if not ids:
        return 0
    deleted = await safe_delete_messages(bot, chat_id, ids)
    await repo.delete_tracked_records(chat_id, ids)
    return deleted


async def cleanup_chat(
    bot: Bot,
    repo: Repository,
    user_id: int,
    chat_id: int,
    *,
    keep_message_ids: Iterable[int] = (),
) -> int:
    """Wipes all tracked ephemeral messages for this user/chat; DB lectures remain untouched."""
    return await clear_by_role(
        bot,
        repo,
        user_id,
        chat_id,
        EPHEMERAL_ROLES,
        exclude_message_ids=keep_message_ids,
    )


async def replace_panel(
    bot: Bot,
    repo: Repository,
    user_id: int,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
    *,
    clear_status: bool = True,
    clear_ephemeral: bool = False,
) -> Message:
    """Deletes old panel/status (and optionally artifacts in smart mode), then sends one fresh panel."""
    roles_to_clear = ["panel"]
    if clear_status:
        roles_to_clear.append("status")
    if clear_ephemeral:
        roles_to_clear.extend(ARTIFACT_ROLES)
    await clear_by_role(bot, repo, user_id, chat_id, roles_to_clear)
    msg = await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        reply_markup=reply_markup,
        disable_web_page_preview=True,
    )
    await track_message(repo, user_id, chat_id, msg.message_id, "panel")
    return msg


async def dismiss_message(
    bot: Bot,
    repo: Repository,
    user_id: int,
    chat_id: int,
    message_id: int,
) -> bool:
    """Strictly verifies ownership and deletes a single ephemeral message from chat & DB."""
    tracked = await repo.get_tracked_message(chat_id, message_id)
    if tracked is not None:
        if int(tracked["user_id"]) != user_id:
            return False
    elif chat_id != user_id:
        return False

    await safe_delete_messages(bot, chat_id, [message_id])
    await repo.delete_tracked_records(chat_id, [message_id])
    return True


async def sweep_due_messages(
    bot: Bot,
    repo: Repository,
    *,
    now: datetime | None = None,
    limit: int = 100,
) -> int:
    """Deletes all tracked messages whose delete_at <= now, safe across restarts."""
    now_iso = (now if now is not None else datetime.now(UTC)).isoformat()
    due_rows: list[dict[str, Any]] = await repo.list_due_tracked_messages(now_iso, limit=limit)
    if not due_rows:
        return 0

    grouped: dict[int, list[int]] = defaultdict(list)
    for row in due_rows:
        grouped[int(row["chat_id"])].append(int(row["message_id"]))

    total_deleted = 0
    for chat_id, msg_ids in grouped.items():
        total_deleted += await safe_delete_messages(bot, chat_id, msg_ids)
        await repo.delete_tracked_records(chat_id, msg_ids)
    return total_deleted


def start_sweeper(
    bot: Bot,
    repo: Repository,
    interval_sec: float = 15.0,
) -> asyncio.Task[None]:
    """Starts the persistent background auto-delete sweeper (runs once immediately on boot)."""

    async def _loop() -> None:
        while True:
            try:
                swept = await sweep_due_messages(bot, repo)
                if swept:
                    logger.debug("Chat sweeper deleted %d due messages", swept)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Chat sweeper cycle failed")
            await asyncio.sleep(max(1.0, interval_sec))

    return asyncio.create_task(_loop(), name="lectra-chat-sweeper")
