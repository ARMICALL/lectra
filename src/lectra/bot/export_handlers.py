"""Callback handlers for Word (.docx) and Anki (.csv) exports."""

from __future__ import annotations

import contextlib
import json
import logging

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, Message

from lectra.bot.keyboards import parse_export_callback
from lectra.bot.messages_fa import (
    EXPORT_ANKI_CAPTION,
    EXPORT_DOCX_ERROR,
    EXPORT_NO_TRANSCRIPT,
    EXPORT_PREPARING_ANKI,
    EXPORT_PREPARING_DOCX,
    STUDY_LLM_ERROR,
    format_short_date,
    safe_job_title,
)
from lectra.bot.study_handlers import _row_to_transcript_result
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.anki_exporter import export_anki_csv
from lectra.export.docx_exporter import DOCX_CACHE_KIND, build_lecture_docx
from lectra.export.file_cache import ExportFileCache
from lectra.export.formatter import format_duration_fa
from lectra.llm.router import LLMAllProvidersFailedError, LLMRouter
from lectra.llm.schemas import AnkiDeckOutput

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
    llm_router: LLMRouter,
    settings: Settings,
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
        await _handle_docx_export(callback.message, route.job_id, job, t_row, repo, settings)
    elif route.fmt == "anki":
        await _handle_anki_export(callback.message, route.job_id, t_row, repo, llm_router)


async def _handle_docx_export(
    msg: Message,
    job_id: int,
    job: dict,
    t_row: dict,
    repo: Repository,
    settings: Settings,
) -> None:
    status_msg = await msg.answer(EXPORT_PREPARING_DOCX, parse_mode="HTML")
    doc_path = None
    try:
        user_id = int(job["user_id"])
        cache = ExportFileCache(settings.resolved_export_cache_dir)
        cached_docx = cache.get(user_id, job_id, DOCX_CACHE_KIND, "docx")
        if cached_docx is not None:
            await msg.answer_document(
                BufferedInputFile(cached_docx, filename=f"lectra_{job_id}.docx")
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
        await msg.answer_document(
            FSInputFile(str(doc_path), filename=f"lectra_{job_id}.docx")
        )
    except Exception:
        logger.exception("DOCX export failed for job %s", job_id)
        await msg.answer(EXPORT_DOCX_ERROR, parse_mode="HTML")
    finally:
        if doc_path is not None:
            doc_path.unlink(missing_ok=True)
        with contextlib.suppress(TelegramBadRequest):
            await status_msg.delete()


async def _handle_anki_export(
    msg: Message,
    job_id: int,
    t_row: dict,
    repo: Repository,
    llm_router: LLMRouter,
) -> None:
    transcript_id = int(t_row["id"])
    cached = await repo.get_study_artifact(transcript_id, "anki")
    deck: AnkiDeckOutput | None = None
    if cached is not None:
        try:
            deck = AnkiDeckOutput.model_validate_json(str(cached["content_json"]))
        except Exception:  # noqa: BLE001 - regenerate cleanly if stale schema
            deck = None

    status_msg: Message | None = None
    if deck is None:
        status_msg = await msg.answer(EXPORT_PREPARING_ANKI, parse_mode="HTML")
        try:
            tr = _row_to_transcript_result(t_row)
            deck, _meta = await llm_router.generate_anki_cards(tr)
            await repo.save_study_artifact(transcript_id, "anki", deck.model_dump_json())
        except LLMAllProvidersFailedError:
            await status_msg.edit_text(STUDY_LLM_ERROR, parse_mode="HTML")
            return
        with contextlib.suppress(TelegramBadRequest):
            await status_msg.delete()

    csv_bytes = export_anki_csv(deck)
    await msg.answer_document(
        BufferedInputFile(csv_bytes, filename=f"lectra_{job_id}_anki.csv"),
        caption=EXPORT_ANKI_CAPTION,
        parse_mode="HTML",
    )
