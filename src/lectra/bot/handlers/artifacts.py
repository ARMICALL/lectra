"""Inline keyboard callback handlers for artifact retrieval, cancel, and LLM retry."""

from __future__ import annotations

import contextlib
import html
import json
import logging

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from lectra.bot.chat_cleaner import (
    ARTIFACT_ROLES,
    auto_delete_caption_note,
    clear_by_role,
    track_message,
)
from lectra.bot.keyboards import (
    build_close_keyboard,
    build_result_keyboard,
    parse_artifact_callback,
    parse_cancel_callback,
    parse_retry_llm_callback,
)
from lectra.bot.menu_keyboards import build_main_menu_keyboard
from lectra.bot.messages_fa import MENU_HOME_TEXT, format_error_fa, format_short_date
from lectra.bot.progress import ProgressEditor
from lectra.bot.search_handlers import SearchPromptStore
from lectra.bot.study_sessions import StudySessionStore
from lectra.config import Settings
from lectra.db.repository import Repository, compute_l2_cache_key
from lectra.export.file_cache import ExportFileCache
from lectra.export.formatter import (
    RLM,
    artifact_to_markdown,
    export_md,
    export_txt,
    format_duration_fa,
    format_html_summary,
    utf16_len,
)
from lectra.export.pdf_exporter import (
    PDF_CACHE_VERSION,
    PDFExportError,
    artifact_to_pdf_payload,
    build_study_guide_pdf_payload,
    has_structured_study_content,
    render_pdf_with_typst,
)
from lectra.llm.context import _row_to_full_transcript
from lectra.llm.prompts import PROMPT_VERSION
from lectra.llm.router import LLMAllProvidersFailedError, LLMRouter
from lectra.llm.telemetry import estimate_cost_usd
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
    "fa": "translation_fa",
    "kp": "study_guide",
    "ex": "exam_points",
    "si": "si_digest",
}
_ANALYTICAL_SYNTHESIS_STATUS = f"{RLM}⏳ در حال تحلیل عمیق جلسه و نگارش جزوه PDF…"
_STUDY_PDF_LLM_UNAVAILABLE = (
    f"{RLM}⚠️ سرویس هوش مصنوعی موقتاً برای تحلیل و ساخت جزوه PDF در دسترس نیست.\n"
    f"{RLM}💡 می‌توانید کمی بعد دوباره روی «📄 جزوه PDF» بزنید یا برای دریافت متن خام از دکمه «📃 متن کامل (TXT)» استفاده کنید."
)


def _safe_json_dict(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _is_meaningful_key_points(kp_json: dict) -> bool:
    return bool(kp_json.get("sections") or kp_json.get("executive_summary_fa"))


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
        await track_message(repo, user_id, msg.chat.id, msg.message_id, "panel")
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        with contextlib.suppress(TelegramBadRequest):
            await msg.delete()
        new_msg = await msg.answer(
            MENU_HOME_TEXT,
            parse_mode="HTML",
            reply_markup=main_kb,
            disable_web_page_preview=True,
        )
        if isinstance(new_msg, Message) and getattr(new_msg, "message_id", None):
            await track_message(repo, user_id, msg.chat.id, new_msg.message_id, "panel")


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


async def _ensure_analytical_key_points(
    callback: CallbackQuery,
    tid: int,
    t_row: dict,
    repo: Repository,
    llm_router: LLMRouter | None,
) -> dict | None:
    """Returns fresh v2.0.0 analytical key_points, synthesizing on demand if missing/stale."""
    existing_art = await repo.get_artifact_for_transcript(tid, "key_points")
    existing_json = _safe_json_dict(existing_art.get("content_json") if existing_art else None)
    existing_ver = str(existing_art.get("prompt_version") or "") if existing_art else ""

    if existing_ver == PROMPT_VERSION and _is_meaningful_key_points(existing_json):
        return existing_json

    if llm_router is None:
        return existing_json if _is_meaningful_key_points(existing_json) else None

    assert callback.message is not None
    status_msg = await callback.message.answer(_ANALYTICAL_SYNTHESIS_STATUS, parse_mode="HTML")
    try:
        tr = _row_to_full_transcript(t_row)
        kp_out, meta = await llm_router.generate_key_points(tr)
        kp_json = kp_out.model_dump()
        cache_key = compute_l2_cache_key(
            str(t_row["transcript_sha256"]), PROMPT_VERSION, "key_points", "fa"
        )
        await repo.save_artifact(
            cache_key=cache_key,
            transcript_id=tid,
            task_mode="key_points",
            prompt_version=PROMPT_VERSION,
            target_lang="fa",
            provider=meta.provider,
            model_id=meta.model_id,
            content_md=artifact_to_markdown("key_points", kp_json),
            content_json=json.dumps(kp_json, ensure_ascii=False),
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            latency_ms=meta.latency_ms,
        )
        cost = estimate_cost_usd(
            meta.provider, meta.model_id, meta.input_tokens, meta.output_tokens
        )
        job_id = int(parse_artifact_callback(callback.data)[0]) if parse_artifact_callback(callback.data) else None
        user_id = int(callback.from_user.id) if callback.from_user else None
        await repo.record_llm_usage(
            task_mode="key_points_pdf",
            provider=meta.provider,
            model_id=meta.model_id,
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            est_cost_usd=cost,
            latency_ms=meta.latency_ms,
            user_id=user_id,
            job_id=job_id,
            transcript_id=tid,
        )
        return kp_json
    except LLMAllProvidersFailedError:
        logger.warning("On-demand analytical synthesis unavailable for transcript %s", tid)
        return existing_json if _is_meaningful_key_points(existing_json) else None
    except Exception:
        logger.exception("On-demand analytical synthesis failed for transcript %s", tid)
        return existing_json if _is_meaningful_key_points(existing_json) else None
    finally:
        with contextlib.suppress(TelegramBadRequest):
            await status_msg.delete()


async def _send_study_guide_pdf(
    callback: CallbackQuery,
    job_id: int,
    tid: int,
    title: str,
    meta_line: str,
    t_row: dict,
    repo: Repository,
    settings: Settings,
    llm_router: LLMRouter | None,
    bot: Bot | None = None,
) -> None:
    assert callback.message is not None
    assert callback.from_user is not None
    filename = f"lectra_{job_id}_study_guide.pdf"
    user_id = int(callback.from_user.id)
    cache = ExportFileCache(settings.resolved_export_cache_dir)
    cache_kind = f"kp_{PDF_CACHE_VERSION}"

    cached_pdf = cache.get(user_id, job_id, cache_kind, "pdf")
    if cached_pdf is not None:
        await _deliver_ephemeral_doc(callback, cached_pdf, filename, repo, bot=bot)
        return

    kp_json = await _ensure_analytical_key_points(callback, tid, t_row, repo, llm_router)
    cheat_row = await repo.get_study_artifact(tid, "cheat_sheet")
    exam_row = await repo.get_artifact_for_transcript(tid, "exam_points")
    payload = build_study_guide_pdf_payload(
        key_points=kp_json,
        cheat_sheet=_safe_json_dict(cheat_row.get("content_json") if cheat_row else None),
        exam_points=_safe_json_dict(exam_row.get("content_json") if exam_row else None),
        fallback_title=title,
        meta_line=meta_line,
    )
    if not has_structured_study_content(payload):
        await callback.message.answer(_STUDY_PDF_LLM_UNAVAILABLE, parse_mode="HTML")
        return

    await _send_pdf(callback, job_id, "kp", payload, filename, settings, repo=repo, bot=bot)


async def _deliver_ephemeral_doc(
    callback: CallbackQuery,
    data: bytes,
    filename: str,
    repo: Repository | None = None,
    bot: Bot | None = None,
) -> None:
    assert callback.message is not None
    assert callback.from_user is not None
    user_id = int(callback.from_user.id)
    chat_id = callback.message.chat.id if isinstance(callback.message, Message) else user_id
    mode = "smart"
    if repo is not None:
        mode = await repo.get_clean_chat_mode(user_id)
        if bot is not None and mode == "smart":
            await clear_by_role(bot, repo, user_id, chat_id, ARTIFACT_ROLES)
    caption = auto_delete_caption_note(mode) if repo is not None else None
    sent = await callback.message.answer_document(
        BufferedInputFile(data, filename),
        caption=caption,
        reply_markup=build_close_keyboard(),
    )
    if repo is not None and sent is not None and isinstance(getattr(sent, "message_id", None), int):
        await track_message(
            repo, user_id, chat_id, sent.message_id, "artifact", mode=mode, apply_auto_timer=True
        )


@router.callback_query(lambda c: parse_artifact_callback(c.data) is not None)
async def handle_artifact_cb(
    callback: CallbackQuery,
    repo: Repository,
    settings: Settings,
    llm_router: LLMRouter | None = None,
    bot: Bot | None = None,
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
    raw_lang = str(t_row.get("detected_lang") or "—")
    lang_label = "فارسی" if raw_lang.lower().startswith("fa") else raw_lang
    date_str = format_short_date(job.get("finished_at") or job.get("created_at"))
    meta_parts = []
    if date_str != "—":
        meta_parts.append(f"تاریخ: {date_str}")
    meta_parts.append(f"مدت: {format_duration_fa(float(t_row['duration_sec']))}")
    meta_parts.append(f"زبان: {lang_label}")
    meta_line = " · ".join(meta_parts)
    base_name = f"lectra_{job_id}_{_KIND_FILENAMES[kind]}"
    tid = int(t_row["id"])

    if kind == "tr":
        text = str(t_row["plain_text"])
        if fmt == "txt":
            data = export_txt(text)
            await _deliver_ephemeral_doc(callback, data, f"{base_name}.txt", repo, bot=bot)
        elif fmt == "md":
            data = export_md(title, text)
            await _deliver_ephemeral_doc(callback, data, f"{base_name}.md", repo, bot=bot)
        elif fmt == "pdf":
            # Never dump raw transcript sentences into PDF; synthesize analytical study guide.
            await _send_study_guide_pdf(
                callback, job_id, tid, title, meta_line, t_row, repo, settings, llm_router, bot=bot
            )
        return

    if kind == "kp" and fmt == "pdf":
        await _send_study_guide_pdf(
            callback, job_id, tid, title, meta_line, t_row, repo, settings, llm_router, bot=bot
        )
        return

    mode = _KIND_TO_MODE[kind]
    art = await repo.get_artifact_for_transcript(tid, mode)
    if art is None:
        await callback.message.answer(format_error_fa("LLM_UNAVAILABLE"), parse_mode="HTML")
        return

    content_md = str(art["content_md"])
    content_json = _safe_json_dict(art.get("content_json"))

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
        await _send_pdf(callback, job_id, kind, payload, f"{base_name}.pdf", settings, repo=repo, bot=bot)


async def _send_pdf(
    callback: CallbackQuery,
    job_id: int,
    kind: str,
    payload: dict,
    filename: str,
    settings: Settings,
    *,
    repo: Repository | None = None,
    bot: Bot | None = None,
) -> None:
    assert callback.message is not None
    assert callback.from_user is not None
    user_id = int(callback.from_user.id)
    cache = ExportFileCache(settings.resolved_export_cache_dir)
    cache_kind = f"{kind}_{PDF_CACHE_VERSION}"
    cached_pdf = cache.get(user_id, job_id, cache_kind, "pdf")
    if cached_pdf is not None:
        await _deliver_ephemeral_doc(callback, cached_pdf, filename, repo, bot=bot)
        return
    try:
        pdf_bytes = await render_pdf_with_typst(
            payload,
            typst_bin=settings.typst_bin,
            template_path=settings.pdf_template_path,
            fonts_dir=settings.fonts_dir,
            timeout_sec=settings.pdf_timeout_sec,
        )
        cache.put(user_id, job_id, cache_kind, "pdf", pdf_bytes)
        await _deliver_ephemeral_doc(callback, pdf_bytes, filename, repo, bot=bot)
    except PDFExportError as exc:
        logger.warning("PDF export failed: %s", exc)
        await callback.message.answer(
            f"{RLM}⚠️ ساخت فایل PDF موقتاً ناموفق بود؛ می‌توانید نسخه Word یا TXT را دریافت کنید.",
            parse_mode="HTML",
        )
