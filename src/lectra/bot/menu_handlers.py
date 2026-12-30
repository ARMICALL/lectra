"""In-place interactive Persian menu handlers and /menu, /history commands."""

from __future__ import annotations

import contextlib
import json
import logging
import math

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from lectra.bot.chat_cleaner import (
    ARTIFACT_ROLES,
    cleanup_chat,
    clear_by_role,
    dismiss_message,
    replace_panel,
    track_message,
)
from lectra.bot.keyboards import parse_chat_callback
from lectra.bot.menu_keyboards import (
    GUIDE_MAX_STEP,
    GUIDE_MIN_STEP,
    HISTORY_PAGE_SIZE,
    build_back_home_keyboard,
    build_chat_settings_keyboard,
    build_guide_keyboard,
    build_history_keyboard,
    build_job_detail_keyboard,
    build_main_menu_keyboard,
    build_new_menu_keyboard,
    build_new_step2_keyboard,
    build_quota_keyboard,
    build_summary_back_keyboard,
    parse_menu_callback,
)
from lectra.bot.messages_fa import (
    CHAT_CLEANED_TOAST,
    CHAT_CLOSE_DENIED,
    CHAT_MODE_UPDATED_TOAST,
    MENU_ABOUT_TEXT,
    MENU_GUIDE_STEPS,
    MENU_HOME_TEXT,
    MENU_NEW_GUIDANCE,
    MENU_NEW_TEXT,
    MENU_SEARCH_PROMPT,
    USAGE_ADMIN_ONLY_MSG,
    render_chat_settings_text,
    render_history_text,
    render_job_detail_text,
    render_quota_text,
    render_usage_report_html,
)
from lectra.bot.search_handlers import SearchPromptStore
from lectra.bot.study_sessions import StudySessionStore
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.formatter import RLM, format_html_summary, utf16_len
from lectra.security.rate_limit import format_quota_reset_fa

logger = logging.getLogger(__name__)
router = Router(name="menu")


async def safe_answer(
    callback: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    """Always dismiss Telegram's loading spinner without failing on stale queries."""
    with contextlib.suppress(TelegramBadRequest):
        if text is None:
            await callback.answer()
        else:
            await callback.answer(text, show_alert=show_alert)


async def safe_edit_menu(
    callback: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    """Edits the originating menu message in place, ignoring 'message is not modified'."""
    msg = callback.message
    if not isinstance(msg, Message):
        return
    try:
        await msg.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


async def build_quota_view(repo: Repository, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    stats = await repo.get_user_dashboard_stats(user_id)
    if stats is None:
        return MENU_HOME_TEXT, build_main_menu_keyboard()
    return render_quota_text(stats, format_quota_reset_fa()), build_quota_keyboard()


async def build_history_view(
    repo: Repository, user_id: int, requested_page: int
) -> tuple[str, InlineKeyboardMarkup]:
    page = max(0, requested_page)
    items, total = await repo.list_user_completed_jobs(
        user_id,
        limit=HISTORY_PAGE_SIZE,
        offset=page * HISTORY_PAGE_SIZE,
    )
    total_pages = max(1, math.ceil(total / HISTORY_PAGE_SIZE)) if total > 0 else 1
    if total > 0 and page >= total_pages:
        page = total_pages - 1
        items, total = await repo.list_user_completed_jobs(
            user_id,
            limit=HISTORY_PAGE_SIZE,
            offset=page * HISTORY_PAGE_SIZE,
        )
    return (
        render_history_text(items, page, total_pages, total),
        build_history_keyboard(items, page, total_pages),
    )


@router.message(Command("menu"))
async def cmd_menu(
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


@router.message(Command("history"))
async def cmd_history(
    message: Message,
    repo: Repository,
    bot: Bot | None = None,
) -> None:
    if message.from_user is None:
        return
    text, kb = await build_history_view(repo, message.from_user.id, 0)
    if bot is not None:
        await replace_panel(bot, repo, int(message.from_user.id), message.chat.id, text, kb)
        return
    await message.answer(
        text,
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )


@router.message(Command("usage"))
async def cmd_usage(
    message: Message,
    repo: Repository,
    settings: Settings | None = None,
    bot: Bot | None = None,
) -> None:
    if message.from_user is None:
        return
    user_id = int(message.from_user.id)
    admin_ids = settings.admin_user_id_set if settings is not None else frozenset()
    user_row = await repo.get_user(user_id)
    is_admin = (user_row is not None and user_row.get("role") == "admin") or (user_id in admin_ids)

    if admin_ids and not is_admin:
        await message.answer(USAGE_ADMIN_ONLY_MSG, parse_mode="HTML")
        return

    if is_admin:
        report = await repo.get_usage_report(user_id=None)
        scope_label = "کل سیستم"
    else:
        report = await repo.get_usage_report(user_id=user_id)
        scope_label = "حساب شما"

    text = render_usage_report_html(report, scope_label=scope_label)
    kb = build_back_home_keyboard()
    if bot is not None:
        await replace_panel(bot, repo, user_id, message.chat.id, text, kb)
        return
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(lambda c: parse_chat_callback(c.data) is not None)
async def handle_chat_callback(
    callback: CallbackQuery,
    bot: Bot,
    repo: Repository,
    settings: Settings | None = None,
) -> None:
    route = parse_chat_callback(callback.data)
    if route is None or callback.from_user is None or not isinstance(callback.message, Message):
        await safe_answer(callback)
        return

    user_id = int(callback.from_user.id)
    chat_id = callback.message.chat.id
    webapp_url = settings.safe_webapp_url if settings is not None else ""

    if route.action == "close":
        target_id = route.message_id if route.message_id is not None else callback.message.message_id
        ok = await dismiss_message(bot, repo, user_id, chat_id, target_id)
        if not ok:
            await safe_answer(callback, CHAT_CLOSE_DENIED, show_alert=True)
            return
        await safe_answer(callback)
        return

    if route.action == "clean":
        await safe_answer(callback, CHAT_CLEANED_TOAST)
        # Ensure the clicked panel itself is removed cleanly too.
        await track_message(repo, user_id, chat_id, callback.message.message_id, "panel")
        await cleanup_chat(bot, repo, user_id, chat_id)
        msg = await bot.send_message(
            chat_id=chat_id,
            text=MENU_HOME_TEXT,
            parse_mode="HTML",
            reply_markup=build_main_menu_keyboard(webapp_url=webapp_url),
            disable_web_page_preview=True,
        )
        await track_message(repo, user_id, chat_id, msg.message_id, "panel")
        return

    if route.action == "settings":
        mode = await repo.get_clean_chat_mode(user_id)
        await safe_edit_menu(
            callback, render_chat_settings_text(mode), build_chat_settings_keyboard(mode)
        )
        await track_message(repo, user_id, chat_id, callback.message.message_id, "panel")
        await safe_answer(callback)
        return

    if route.action == "mode" and route.mode is not None:
        saved = await repo.set_clean_chat_mode(user_id, route.mode)
        await safe_edit_menu(
            callback, render_chat_settings_text(saved), build_chat_settings_keyboard(saved)
        )
        await track_message(repo, user_id, chat_id, callback.message.message_id, "panel")
        await safe_answer(callback, CHAT_MODE_UPDATED_TOAST)
        return

    await safe_answer(callback)


@router.callback_query(lambda c: parse_menu_callback(c.data) is not None)
async def handle_menu_callback(
    callback: CallbackQuery,
    repo: Repository,
    search_prompts: SearchPromptStore | None = None,
    settings: Settings | None = None,
    bot: Bot | None = None,
    study_sessions: StudySessionStore | None = None,
) -> None:
    route = parse_menu_callback(callback.data)
    if route is None or callback.from_user is None:
        await safe_answer(callback)
        return

    user_id = int(callback.from_user.id)
    webapp_url = settings.safe_webapp_url if settings is not None else ""
    if isinstance(callback.message, Message):
        await track_message(repo, user_id, callback.message.chat.id, callback.message.message_id, "panel")

    if route.action == "home":
        if study_sessions is not None:
            study_sessions.end_session(user_id)
        if search_prompts is not None:
            search_prompts.clear(user_id)
        is_adm = bool(settings is not None and settings.is_admin(user_id))
        kb = build_main_menu_keyboard(webapp_url=webapp_url, is_admin=is_adm)
        if bot is not None and isinstance(callback.message, Message):
            mode = await repo.get_clean_chat_mode(user_id)
            if mode == "smart":
                await clear_by_role(bot, repo, user_id, callback.message.chat.id, ARTIFACT_ROLES)
        try:
            await safe_edit_menu(callback, MENU_HOME_TEXT, kb)
        except TelegramBadRequest:
            if bot is not None and isinstance(callback.message, Message):
                await replace_panel(bot, repo, user_id, callback.message.chat.id, MENU_HOME_TEXT, kb)
        await safe_answer(callback)
        return

    if route.action == "new":
        await safe_edit_menu(callback, MENU_NEW_TEXT, build_new_menu_keyboard())
        await safe_answer(callback)
        return

    if route.action == "new_kind":
        guidance = MENU_NEW_GUIDANCE.get(route.kind or "", MENU_NEW_TEXT)
        await safe_edit_menu(callback, guidance, build_new_step2_keyboard())
        await safe_answer(callback)
        return

    if route.action == "quota":
        text, kb = await build_quota_view(repo, user_id)
        await safe_edit_menu(callback, text, kb)
        await safe_answer(callback)
        return

    if route.action == "history":
        text, kb = await build_history_view(repo, user_id, route.page or 0)
        await safe_edit_menu(callback, text, kb)
        await safe_answer(callback)
        return

    if route.action == "job":
        job_id = route.job_id
        page = max(0, route.page or 0)
        if job_id is None:
            await safe_answer(callback, "دسترسی مجاز نیست.", show_alert=True)
            return
        detail = await repo.get_user_job_detail(user_id, job_id)
        if detail is None or int(detail["user_id"]) != user_id:
            await safe_answer(callback, "دسترسی مجاز نیست.", show_alert=True)
            return
        if bot is not None and isinstance(callback.message, Message):
            mode = await repo.get_clean_chat_mode(user_id)
            if mode == "smart":
                await clear_by_role(bot, repo, user_id, callback.message.chat.id, ARTIFACT_ROLES)
        kb = build_job_detail_keyboard(
            job_id=job_id,
            page=page,
            detected_lang=str(detail.get("detected_lang") or "fa"),
            has_llm=bool(detail.get("has_llm")),
            webapp_url=webapp_url,
        )
        await safe_edit_menu(callback, render_job_detail_text(detail), kb)
        await safe_answer(callback)
        return

    if route.action == "sum":
        job_id = route.job_id
        page = max(0, route.page or 0)
        if job_id is None:
            await safe_answer(callback, "دسترسی مجاز نیست.", show_alert=True)
            return
        detail = await repo.get_user_job_detail(user_id, job_id)
        if detail is None or int(detail["user_id"]) != user_id:
            await safe_answer(callback, "دسترسی مجاز نیست.", show_alert=True)
            return
        tid = detail.get("transcript_id")
        if tid is None:
            await safe_answer(callback, "خلاصه برای این جلسه موجود نیست.", show_alert=True)
            return
        art = await repo.get_artifact_for_transcript(int(tid), "key_points")
        if art is None:
            await safe_answer(callback, "خلاصه هوشمند برای این جلسه آماده نیست.", show_alert=True)
            return
        try:
            kp_json = json.loads(art["content_json"]) if art.get("content_json") else {}
        except json.JSONDecodeError:
            kp_json = {}
        lang = str(detail.get("detected_lang") or "fa")
        dur = float(detail.get("duration_sec") or 0.0)
        summary_html = format_html_summary(kp_json, detected_lang=lang, duration_sec=dur)
        kb = build_summary_back_keyboard(job_id, page, lang, has_llm=True)
        if utf16_len(summary_html) <= 4096:
            await safe_edit_menu(callback, summary_html, kb)
        else:
            await safe_edit_menu(
                callback,
                f"{RLM}⚠️ خلاصه طولانی است؛ از دکمه‌های زیر فایل کامل را دریافت کنید.",
                kb,
            )
        await safe_answer(callback)
        return

    if route.action == "guide":
        step = max(GUIDE_MIN_STEP, min(GUIDE_MAX_STEP, route.step or GUIDE_MIN_STEP))
        await safe_edit_menu(callback, MENU_GUIDE_STEPS[step], build_guide_keyboard(step))
        await safe_answer(callback)
        return

    if route.action == "about":
        await safe_edit_menu(callback, MENU_ABOUT_TEXT, build_back_home_keyboard())
        await safe_answer(callback)
        return

    if route.action == "search":
        if search_prompts is not None:
            search_prompts.arm(user_id)
        await safe_edit_menu(callback, MENU_SEARCH_PROMPT, build_back_home_keyboard())
        await safe_answer(callback)
        return

    await safe_answer(callback)
