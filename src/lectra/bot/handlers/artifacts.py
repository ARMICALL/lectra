"""Inline keyboard callback handlers for artifact retrieval, cancel, and LLM retry."""

from __future__ import annotations

import contextlib
import html
import json
import logging

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from lectra.bot.keyboards import (
    build_result_keyboard,
    parse_artifact_callback,
    parse_cancel_callback,
    parse_retry_llm_callback,
)
from lectra.bot.menu_keyboards import build_main_menu_keyboard
from lectra.bot.messages_fa import MENU_HOME_TEXT, format_error_fa
from lectra.bot.progress import ProgressEditor
from lectra.bot.search_handlers import SearchPromptStore
from lectra.bot.study_sessions import StudySessionStore
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.file_cache import ExportFileCache
from lectra.export.formatter import (
    RLM,
    export_md,
    export_srt,
    export_timestamped_txt,
    export_txt,
    format_duration_fa,
    format_html_summary,
    utf16_len,
)
from lectra.export.pdf_exporter import (
    PDFExportError,
    artifact_to_pdf_payload,
    build_pdf_payload,
    render_pdf_with_typst,
)
from lectra.llm.chunker import format_hhmmss
from lectra.llm.router import LLMAllProvidersFailedError
from lectra.worker.pipeline import LecturePipeline
from lectra.worker.queue import JobQueue

logger = logging.getLogger(__name__)
router = Router(name="artifacts")

_KIND_TO_MODE = {
    "kp": "key_points",
    "ex": "exam_points",
    "si": "si_digest",
    "fa": "translation_fa",
}
_KIND_FILENAMES = {
    "tr": "transcript",
    "ts": "timestamped",
    "fa": "translation_fa",
    "kp": "key_points",
    "ex": "exam_points",
    "si": "si_digest",
}


async def _load_owned_job(callback: CallbackQuery, repo: Repository, job_id: int):
    if callback.from_user is None:
        return None
    job = await repo.get_job(job_id)
    if not job or int(job["user_id"]) != int(callback.from_user.id):
        await callback.answer("دسترسی مجاز نیست.", show_alert=True)
        return None
    return job


@router.callback_query(lambda c: parse_cancel_callback(c.data) is not None)
async def handle_cancel_cb(
    callback: CallbackQuery,
    repo: Repository,
    job_queue: JobQueue,
    settings: Settings | None = None,
    editors: dict[int, ProgressEditor] | None = None,
    study_sessions: StudySessionStore | None = None,
    search_prompts: SearchPromptStore | None = None,
) -> None:
    job_id = parse_cancel_callback(callback.data)
    assert job_id is not None
    job = await _load_owned_job(callback, repo, job_id)
    if job is None:
        return
    user_id = int(callback.from_user.id)

    # Suppress any future edits immediately before awaiting DB/Telegram calls.
    job_queue.cancel_job(job_id)
    if editors is not None:
        ed = editors.pop(job_id, None)
        if ed is not None:
            ed.mark_cancelled()
    await repo.cancel_job_atomic(job_id, user_id)

    if study_sessions is not None:
        study_sessions.end_session(user_id)
    if search_prompts is not None:
        search_prompts.clear(user_id)

    await callback.answer("عملیات لغو شد")

    webapp_url = settings.safe_webapp_url if settings is not None else ""
    main_kb = build_main_menu_keyboard(webapp_url=webapp_url)
    msg = callback.message
    if not isinstance(msg, Message):
        return
    try:
        await msg.edit_text(
            MENU_HOME_TEXT,
            parse_mode="HTML",
            reply_markup=main_kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        with contextlib.suppress(TelegramBadRequest):
            await msg.delete()
        await msg.answer(
            MENU_HOME_TEXT,
            parse_mode="HTML",
            reply_markup=main_kb,
            disable_web_page_preview=True,
        )


@router.callback_query(lambda c: parse_retry_llm_callback(c.data) is not None)
async def handle_retry_llm_cb(
    callback: CallbackQuery,
    repo: Repository,
    pipeline: LecturePipeline,
    settings: Settings | None = None,
) -> None:
    job_id = parse_retry_llm_callback(callback.data)
    assert job_id is not None
    job = await _load_owned_job(callback, repo, job_id)
    if job is None or not job.get("transcript_id") or callback.message is None:
        return
    await callback.answer("در حال تلاش مجدد…")
    tid = int(job["transcript_id"])
    t_row = await repo.get_transcript(tid)
    if t_row is None:
        return
    try:
        _ok, hit_level, kp_json = await pipeline.generate_llm_artifacts(tid)
    except LLMAllProvidersFailedError:
        await callback.message.answer(format_error_fa("LLM_UNAVAILABLE"), parse_mode="HTML")
        return

    summary_html = format_html_summary(
        kp_json or {},
        detected_lang=str(t_row["detected_lang"]),
        duration_sec=float(t_row["duration_sec"]),
        cache_hit_level=hit_level,
    )
    webapp_url = settings.safe_webapp_url if settings is not None else ""
    kb = build_result_keyboard(
        job_id, str(t_row["detected_lang"]), has_llm_artifacts=True, webapp_url=webapp_url
    )
    await callback.message.answer(summary_html, parse_mode="HTML", reply_markup=kb)


@router.callback_query(lambda c: parse_artifact_callback(c.data) is not None)
async def handle_artifact_cb(
    callback: CallbackQuery, repo: Repository, settings: Settings
) -> None:
    parsed = parse_artifact_callback(callback.data)
    assert parsed is not None
    job_id, kind, fmt = parsed
    job = await _load_owned_job(callback, repo, job_id)
    if job is None or not job.get("transcript_id") or callback.message is None:
        return
    t_row = await repo.get_transcript(int(job["transcript_id"]))
    if t_row is None:
        await callback.answer("فایل یافت نشد.", show_alert=True)
        return

    await callback.answer()
    title = str(t_row.get("title") or "جلسه آموزشی")
    meta_line = f"مدت: {format_duration_fa(float(t_row['duration_sec']))} · زبان: {t_row['detected_lang']}"
    base_name = f"lectra_{job_id}_{_KIND_FILENAMES[kind]}"

    if kind == "tr":
        text = str(t_row["plain_text"])
        if fmt == "txt":
            data = export_txt(text)
            await callback.message.answer_document(BufferedInputFile(data, f"{base_name}.txt"))
        elif fmt == "md":
            data = export_md(title, text)
            await callback.message.answer_document(BufferedInputFile(data, f"{base_name}.md"))
        elif fmt == "pdf":
            segs = json.loads(t_row["segments_json"] or "[]")
            payload = build_pdf_payload(
                title=title,
                kind_label="متن کامل کلاس",
                meta_line=meta_line,
                paragraphs=[
                    {"timestamp": format_hhmmss(float(s.get("start_sec", 0.0))), "text": s.get("text", "")}
                    for s in segs
                ],
            )
            await _send_pdf(callback, job_id, "tr", payload, f"{base_name}.pdf", settings)
        return

    if kind == "ts":
        segs = json.loads(t_row["segments_json"] or "[]")
        if fmt == "srt":
            await callback.message.answer_document(
                BufferedInputFile(export_srt(segs), f"{base_name}.srt")
            )
        else:
            await callback.message.answer_document(
                BufferedInputFile(export_timestamped_txt(segs), f"{base_name}.txt")
            )
        return

    mode = _KIND_TO_MODE[kind]
    art = await repo.get_artifact_for_transcript(int(t_row["id"]), mode)
    if art is None:
        await callback.message.answer(format_error_fa("LLM_UNAVAILABLE"), parse_mode="HTML")
        return

    content_md = str(art["content_md"])
    content_json = json.loads(art["content_json"]) if art.get("content_json") else {}

    if fmt == "md":
        if kind == "ex" and utf16_len(content_md) <= 3800:
            await callback.message.answer(
                f"{RLM}<pre>{html.escape(content_md)}</pre>", parse_mode="HTML"
            )
        else:
            await callback.message.answer_document(
                BufferedInputFile(content_md.encode("utf-8"), f"{base_name}.md")
            )
    elif fmt == "pdf":
        payload = artifact_to_pdf_payload(mode, content_json, meta_line=meta_line)
        await _send_pdf(callback, job_id, kind, payload, f"{base_name}.pdf", settings)


async def _send_pdf(
    callback: CallbackQuery,
    job_id: int,
    kind: str,
    payload: dict,
    filename: str,
    settings: Settings,
) -> None:
    assert callback.message is not None
    assert callback.from_user is not None
    user_id = int(callback.from_user.id)
    cache = ExportFileCache(settings.resolved_export_cache_dir)
    cached_pdf = cache.get(user_id, job_id, kind, "pdf")
    if cached_pdf is not None:
        await callback.message.answer_document(BufferedInputFile(cached_pdf, filename))
        return
    try:
        pdf_bytes = await render_pdf_with_typst(
            payload,
            typst_bin=settings.typst_bin,
            template_path=settings.pdf_template_path,
            fonts_dir=settings.fonts_dir,
            timeout_sec=settings.pdf_timeout_sec,
        )
        cache.put(user_id, job_id, kind, "pdf", pdf_bytes)
        await callback.message.answer_document(BufferedInputFile(pdf_bytes, filename))
    except PDFExportError as exc:
        logger.warning("PDF export failed: %s", exc)
        await callback.message.answer(
            f"{RLM}⚠️ ساخت فایل PDF موقتاً ناموفق بود؛ می‌توانید نسخه MD را دریافت کنید.",
            parse_mode="HTML",
        )
