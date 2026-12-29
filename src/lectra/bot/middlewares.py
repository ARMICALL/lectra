"""aiogram 3.x middlewares for user upsert, ban checks, and safe error boundaries."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from lectra.bot.messages_fa import format_error_fa
from lectra.db.repository import Repository

logger = logging.getLogger(__name__)


class UserContextMiddleware(BaseMiddleware):
    def __init__(self, repo: Repository, default_quota: int = 3) -> None:
        self.repo = repo
        self.default_quota = default_quota

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = getattr(event, "from_user", None)
        if tg_user is not None:
            user_row = await self.repo.upsert_user(
                telegram_id=tg_user.id,
                username=tg_user.username,
                first_name=tg_user.first_name,
                default_quota=self.default_quota,
            )
            if user_row.get("is_banned"):
                if isinstance(event, CallbackQuery):
                    await event.answer("حساب شما محدود شده است.", show_alert=True)
                return None
            data["db_user"] = user_row

        try:
            return await handler(event, data)
        except Exception:
            logger.exception("Unhandled exception in Telegram handler")
            if isinstance(event, Message):
                await event.answer(format_error_fa("FETCH_FAILED"), parse_mode="HTML")
            elif isinstance(event, CallbackQuery):
                await event.answer("خطای غیرمنتظره رخ داد.", show_alert=True)
            return None
