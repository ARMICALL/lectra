"""Global SQLite FTS5 lecture search command and interactive menu search flow."""

from __future__ import annotations

import re
import time
from collections.abc import Callable

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from lectra.bot.menu_keyboards import build_back_home_keyboard, build_search_results_keyboard
from lectra.bot.messages_fa import (
    MENU_SEARCH_PROMPT,
    SEARCH_INVALID_QUERY,
    format_search_results_html,
)
from lectra.db.repository import Repository, sanitize_fts5_query

router = Router(name="search")
_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


class SearchPromptStore:
    """Tracks users waiting to type a search query after tapping menu:search."""

    def __init__(
        self,
        *,
        ttl_sec: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_sec = ttl_sec
        self._clock = clock
        self._pending: dict[int, float] = {}

    def arm(self, user_id: int) -> None:
        self._pending[user_id] = self._clock() + self.ttl_sec

    def is_armed(self, user_id: int) -> bool:
        exp = self._pending.get(user_id)
        if exp is None:
            return False
        if self._clock() >= exp:
            self._pending.pop(user_id, None)
            return False
        return True

    def consume(self, user_id: int) -> bool:
        if not self.is_armed(user_id):
            return False
        self._pending.pop(user_id, None)
        return True

    def clear(self, user_id: int) -> None:
        self._pending.pop(user_id, None)


def is_pending_search_query(message: Message, search_prompts: SearchPromptStore) -> bool:
    """Matches only plain non-command, non-URL text when the user tapped menu:search."""
    if message.from_user is None or not message.text:
        return False
    text = message.text.strip()
    if not text or text.startswith("/") or _URL_RE.search(text):
        return False
    return search_prompts.is_armed(message.from_user.id)


async def _run_search_and_reply(message: Message, repo: Repository, query: str) -> None:
    if message.from_user is None:
        return
    if not sanitize_fts5_query(query):
        await message.answer(
            SEARCH_INVALID_QUERY,
            parse_mode="HTML",
            reply_markup=build_back_home_keyboard(),
        )
        return
    results = await repo.search_user_lectures(message.from_user.id, query, limit=5)
    await message.answer(
        format_search_results_html(query, results),
        parse_mode="HTML",
        reply_markup=build_search_results_keyboard(results),
        disable_web_page_preview=True,
    )


@router.message(Command("search"))
async def cmd_search(
    message: Message,
    command: CommandObject,
    repo: Repository,
    search_prompts: SearchPromptStore,
) -> None:
    if message.from_user is None:
        return
    arg = (command.args or "").strip()
    if not arg:
        search_prompts.arm(message.from_user.id)
        await message.answer(
            MENU_SEARCH_PROMPT,
            parse_mode="HTML",
            reply_markup=build_back_home_keyboard(),
        )
        return
    search_prompts.clear(message.from_user.id)
    await _run_search_and_reply(message, repo, arg)


@router.message(lambda m, search_prompts: is_pending_search_query(m, search_prompts))
async def handle_pending_search_text(
    message: Message,
    repo: Repository,
    search_prompts: SearchPromptStore,
) -> None:
    if message.from_user is None or not message.text:
        return
    if not search_prompts.consume(message.from_user.id):
        return
    await _run_search_and_reply(message, repo, message.text.strip())
