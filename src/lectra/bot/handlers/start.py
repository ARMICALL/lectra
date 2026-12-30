"""Basic bot commands: /start, /help, /quota, /cancel."""

from __future__ import annotations

from aiogram import Bot, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from lectra.bot.chat_cleaner import replace_panel
from lectra.bot.menu_handlers import build_quota_view
from lectra.bot.menu_keyboards import build_guide_keyboard, build_main_menu_keyboard
from lectra.bot.messages_fa import MENU_GUIDE_STEPS, MENU_HOME_TEXT, STUDY_CHAT_EXIT_OK
from lectra.bot.study_sessions import StudySessionStore
from lectra.config import Settings
from lectra.db.repository import INFLIGHT_STATES, Repository
from lectra.export.formatter import RLM
from lectra.worker.queue import JobQueue

router = Router(name="start")


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    bot: Bot | None = None,
    repo: Repository | None = None,
    settings: Settings | None = None,
) -> None:
    webapp_url = settings.safe_webapp_url if settings is not None else ""
    is_adm = bool(settings is not None and message.from_user and settings.is_admin(message.from_user.id))
    kb = build_main_menu_keyboard(webapp_url=webapp_url, is_admin=is_adm)
    if bot is not None and repo is not None and message.from_user is not None:
        await replace_panel(
            bot, repo, int(message.from_user.id), message.chat.id, MENU_HOME_TEXT, kb
        )
        return
    await message.answer(
        MENU_HOME_TEXT,
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )


@router.message(Command("help"))
async def cmd_help(
    message: Message,
    bot: Bot | None = None,
    repo: Repository | None = None,
) -> None:
    kb = build_guide_keyboard(1)
    if bot is not None and repo is not None and message.from_user is not None:
        await replace_panel(
            bot, repo, int(message.from_user.id), message.chat.id, MENU_GUIDE_STEPS[1], kb
        )
        return
    await message.answer(
        MENU_GUIDE_STEPS[1],
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )


@router.message(Command("quota"))
async def cmd_quota(
    message: Message,
    repo: Repository,
    bot: Bot | None = None,
) -> None:
    if message.from_user is None:
        return
    text, kb = await build_quota_view(repo, message.from_user.id)
    if bot is not None:
        await replace_panel(bot, repo, int(message.from_user.id), message.chat.id, text, kb)
        return
    await message.answer(
        text,
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )


@router.message(Command("cancel"))
async def cmd_cancel(
    message: Message,
    repo: Repository,
    job_queue: JobQueue,
    study_sessions: StudySessionStore | None = None,
) -> None:
    if message.from_user is None:
        return
    placeholders = ",".join("?" for _ in INFLIGHT_STATES)
    async with repo.conn.execute(
        f"SELECT id FROM jobs WHERE user_id = ? AND state IN ({placeholders}) ORDER BY id DESC LIMIT 1",
        (message.from_user.id, *INFLIGHT_STATES),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        if study_sessions is not None and study_sessions.end_session(message.from_user.id):
            await message.answer(STUDY_CHAT_EXIT_OK, parse_mode="HTML")
            return
        await message.answer(f"{RLM}ℹ️ در حال حاضر عملیات فعالی برای لغو ندارید.", parse_mode="HTML")
        return
    job_id = int(row[0])
    job_queue.cancel_job(job_id)
    await message.answer(f"{RLM}🚫 درخواست لغو عملیات ثبت شد.", parse_mode="HTML")
