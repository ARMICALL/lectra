"""Callback handler for Word (.docx) export with ephemeral Clean Chat tracking."""

from __future__ import annotations

import contextlib
import json
import logging

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, Message

from lectra.bot.chat_cleaner import (
    ARTIFACT_ROLES,
    auto_delete_caption_note,
    clear_by_role,
    track_message,
)
from lectra.bot.keyboards import build_close_keyboard, parse_export_callback
from lectra.bot.messages_fa import (
    EXPORT_DOCX_ERROR,
    EXPORT_NO_TRANSCRIPT,
    EXPORT_PREPARING_DOCX,
    format_short_date,
    safe_job_title,
)
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.docx_exporter import DOCX_CACHE_KIND, build_lecture_docx
from lectra.export.file_cache import ExportFileCache
from lectra.export.formatter import format_duration_fa

logger = logging.getLogger(__name__)
router = Router(name="export")


async def _safe_answer(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    with contextlib.suppress(TelegramBadRequest):
        if text is None:
            await callback.answer()
        else:
            await callback.answer(text, show_alert=show_alert)


@router.callback_query(lambda c: parse_export_callback(c.data) is not None)
async def handle_export_callback(
    callback: CallbackQuery,
    repo: Repository,
    settings: Settings,
    bot: Bot | None = None,
) -> None:
    route = parse_export_callback(callback.data)
    if route is None or callback.from_user is None or not isinstance(callback.message, Message):
        await _safe_answer(callback)
        return

    user_id = int(callback.from_user.id)
    job = await repo.get_job(route.job_id)
    if job is None or int(job["user_id"]) != user_id:
        await _safe_answer(callback, "دسترسی مجاز نیست.", show_alert=True)
        return

    tid = job.get("transcript_id")
    if tid is None:
        await _safe_answer(callback, "متن جلسه موجود نیست.", show_alert=True)
        await callback.message.answer(EXPORT_NO_TRANSCRIPT, parse_mode="HTML")
        return

    t_row = await repo.get_transcript(int(tid))
    if t_row is None:
        await _safe_answer(callback, "متن جلسه موجود نیست.", show_alert=True)
        await callback.message.answer(EXPORT_NO_TRANSCRIPT, parse_mode="HTML")
        return

    await _safe_answer(callback)
    if route.fmt == "docx":
        await _handle_docx_export(callback.message, route.job_id, job, t_row, repo, settings, bot=bot)


async def _handle_docx_export(
    msg: Message,
    job_id: int,
    job: dict,
    t_row: dict,
    repo: Repository,
    settings: Settings,
    *,
    bot: Bot | None = None,
) -> None:
    user_id = int(job["user_id"])
    chat_id = msg.chat.id if hasattr(msg, "chat") and msg.chat is not None else user_id
    mode = await repo.get_clean_chat_mode(user_id)
    if bot is not None and mode == "smart":
        await clear_by_role(bot, repo, user_id, chat_id, ARTIFACT_ROLES)

    status_msg = await msg.answer(EXPORT_PREPARING_DOCX, parse_mode="HTML")
    if isinstance(getattr(status_msg, "message_id", None), int):
        await track_message(repo, user_id, chat_id, status_msg.message_id, "status")

    doc_path = None
    caption = auto_delete_caption_note(mode)
    close_kb = build_close_keyboard()
    try:
        cache = ExportFileCache(settings.resolved_export_cache_dir)
        cached_docx = cache.get(user_id, job_id, DOCX_CACHE_KIND, "docx")
        if cached_docx is not None:
            sent = await msg.answer_document(
                BufferedInputFile(cached_docx, filename=f"lectra_{job_id}.docx"),
                caption=caption,
                reply_markup=close_kb,
            )
            if sent is not None and isinstance(getattr(sent, "message_id", None), int):
                await track_message(
                    repo, user_id, chat_id, sent.message_id, "artifact", mode=mode, apply_auto_timer=True
                )
            return

        art = await repo.get_artifact_for_transcript(int(t_row["id"]), "key_points")
        kp_json = json.loads(art["content_json"]) if (art and art.get("content_json")) else None
        title = safe_job_title(
            (kp_json or {}).get("title_fa") or t_row.get("title"),
            job.get("source_label"),
            job_id,
            max_len=120,
        )
        date_str = format_short_date(job.get("finished_at") or job.get("created_at"))
        dur_str = format_duration_fa(float(t_row.get("duration_sec") or 0.0))
        meta_line = f"تاریخ: {date_str} | مدت: {dur_str} | زبان: {t_row.get('detected_lang') or '—'}"

        doc_path = build_lecture_docx(
            tmp_dir=settings.tmp_dir,
            title=title,
            meta_line=meta_line,
            key_points_json=kp_json,
            plain_text=str(t_row.get("plain_text") or ""),
        )
        cache.put(user_id, job_id, DOCX_CACHE_KIND, "docx", doc_path.read_bytes())
        sent = await msg.answer_document(
            FSInputFile(str(doc_path), filename=f"lectra_{job_id}.docx"),
            caption=caption,
            reply_markup=close_kb,
        )
        if sent is not None and isinstance(getattr(sent, "message_id", None), int):
            await track_message(
                repo, user_id, chat_id, sent.message_id, "artifact", mode=mode, apply_auto_timer=True
            )
    except Exception:
        logger.exception("DOCX export failed for job %s", job_id)
        await msg.answer(EXPORT_DOCX_ERROR, parse_mode="HTML")
    finally:
        if doc_path is not None:
            doc_path.unlink(missing_ok=True)
        with contextlib.suppress(TelegramBadRequest):
            await status_msg.delete()
        if isinstance(getattr(status_msg, "message_id", None), int):
            await repo.delete_tracked_records(chat_id, [status_msg.message_id])
