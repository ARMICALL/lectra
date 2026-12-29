"""Throttled in-place Telegram progress message editor honoring flood limits."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from lectra.bot.keyboards import build_cancel_keyboard
from lectra.bot.messages_fa import render_progress_text

logger = logging.getLogger(__name__)

TERMINAL_STATES = frozenset({"COMPLETED", "FAILED", "CANCELLED"})


class ProgressEditor:
    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        message_id: int,
        job_id: int,
        min_interval_sec: float = 3.0,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.job_id = job_id
        self.min_interval_sec = min_interval_sec
        self._is_cancelled = is_cancelled
        self._cancelled = False
        self._last_edit_ts = 0.0
        self._last_text = ""

    def mark_cancelled(self) -> None:
        self._cancelled = True

    def _check_cancelled(self) -> bool:
        return self._cancelled or (self._is_cancelled is not None and self._is_cancelled())

    async def update(self, state: str, pct: float = 0.0, detail: str = "") -> None:
        if self._check_cancelled():
            return
        text = render_progress_text(state, pct, detail)
        if text == self._last_text:
            return
        now = time.monotonic()
        if state not in TERMINAL_STATES and (now - self._last_edit_ts) < self.min_interval_sec:
            return
        reply_markup = None if state in TERMINAL_STATES else build_cancel_keyboard(self.job_id)
        if self._check_cancelled():
            return
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            self._last_edit_ts = time.monotonic()
            self._last_text = text
        except TelegramRetryAfter as exc:
            self._last_edit_ts = time.monotonic() + float(exc.retry_after)
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                logger.debug("Progress edit rejected: %s", exc)
        except Exception:
            logger.debug("Progress edit failed", exc_info=True)
