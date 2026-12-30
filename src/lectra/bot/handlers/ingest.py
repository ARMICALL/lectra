"""Handlers for incoming lecture URLs and direct audio/video/voice uploads with shared cache."""

from __future__ import annotations

import asyncio
import logging
import re

from aiogram import Bot, F, Router
from aiogram.types import Message

from lectra.bot.chat_cleaner import ARTIFACT_ROLES, clear_by_role, replace_panel, track_message
from lectra.bot.keyboards import build_cancel_keyboard, build_result_keyboard
from lectra.bot.menu_keyboards import build_back_home_keyboard
from lectra.bot.messages_fa import format_error_fa, render_progress_text
from lectra.cache.content_cache import (
    SingleflightRegistry,
    key_prefix,
    make_telegram_cache_key,
    make_url_cache_key,
)
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.formatter import RLM, format_duration_fa, format_html_summary
from lectra.ingestion.direct_fetcher import fetch_telegram_file
from lectra.security.file_check import sanitize_display_filename
from lectra.security.rate_limit import UserCooldownLimiter
from lectra.security.url_policy import (
    UrlPolicyError,
    canonicalize_url,
    redact_url_for_log,
    validate_and_parse_url,
)
from lectra.worker.pipeline import PipelineJobInput
from lectra.worker.queue import JobQueue

logger = logging.getLogger(__name__)
router = Router(name="ingest")

_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?)]}»\"'"


def _extract_first_url(text: str | None) -> str | None:
    if not text:
        return None
    m = _URL_RE.search(text)
    if not m:
        return None
    return m.group(0).rstrip(_TRAILING_PUNCT)


def _extract_upload(message: Message) -> tuple[str, str, int | None, str] | None:
    if message.audio:
        return (
            message.audio.file_id,
            message.audio.file_unique_id,
            message.audio.file_size,
            sanitize_display_filename(message.audio.file_name or "audio.mp3"),
        )
    if message.voice:
        return (message.voice.file_id, message.voice.file_unique_id, message.voice.file_size, "voice.ogg")
    if message.video:
        return (
            message.video.file_id,
            message.video.file_unique_id,
            message.video.file_size,
            sanitize_display_filename(message.video.file_name or "video.mp4"),
        )
    if message.video_note:
        return (
            message.video_note.file_id,
            message.video_note.file_unique_id,
            message.video_note.file_size,
            "video_note.mp4",
        )
    if message.document:
        mime = (message.document.mime_type or "").lower()
        if mime.startswith(("audio/", "video/")) or (
            message.document.file_name
            and message.document.file_name.lower().endswith(
                (".mp3", ".m4a", ".wav", ".ogg", ".oga", ".opus", ".flac", ".mp4", ".webm", ".mkv")
            )
        ):
            return (
                message.document.file_id,
                message.document.file_unique_id,
                message.document.file_size,
                sanitize_display_filename(message.document.file_name or "lecture.bin"),
            )
    return None


async def _deliver_cloned_cache_hit(
    message: Message,
    repo: Repository,
    *,
    cache_key: str,
    version: str,
    cache_row: dict,
    source_type: str,
    source_domain: str,
    source_label: str,
    existing_job_id: int | None = None,
    webapp_url: str = "",
    bot: Bot | None = None,
) -> None:
    assert message.from_user is not None
    uid = int(message.from_user.id)
    hit_count = await repo.record_content_cache_hit(cache_key, version)
    logger.info("content_cache HIT key=%s hit_count=%d", key_prefix(cache_key), hit_count)
    job_id, _tid, kp_json, has_llm = await repo.clone_from_content_cache(
        user_id=uid,
        chat_id=message.chat.id,
        source_type=source_type,
        source_domain=source_domain,
        source_label=source_label,
        cache_row=cache_row,
        existing_job_id=existing_job_id,
    )
    lang = str(cache_row.get("language") or "fa")
    dur = float(cache_row.get("duration_sec") or 0.0)
    kb = build_result_keyboard(job_id, lang, has_llm, webapp_url=webapp_url)
    if has_llm and kp_json is not None:
        html_out = format_html_summary(
            kp_json, detected_lang=lang, duration_sec=dur, cache_hit_level=2, compact=True
        )
    else:
        html_out = f"{RLM}⏱ مدت: {format_duration_fa(dur)} · از حافظه\n{format_error_fa('LLM_UNAVAILABLE')}"

    if bot is not None:
        mode = await repo.get_clean_chat_mode(uid)
        await replace_panel(
            bot,
            repo,
            uid,
            message.chat.id,
            html_out,
            kb,
            clear_status=True,
            clear_ephemeral=(mode == "smart"),
        )
    else:
        await message.answer(html_out, parse_mode="HTML", reply_markup=kb)


async def _check_pre_quota_gates(
    message: Message,
    repo: Repository,
    cooldown: UserCooldownLimiter,
    settings: Settings | None = None,
) -> bool:
    assert message.from_user is not None
    uid = message.from_user.id
    if settings is not None and settings.is_admin(uid):
        return True
    if await repo.has_active_job(uid):
        await message.answer(format_error_fa("ACTIVE_JOB_EXISTS"), parse_mode="HTML")
        return False
    wait = cooldown.check_and_mark(uid)
    if wait > 0:
        await message.answer(format_error_fa("RATE_LIMITED"), parse_mode="HTML")
        return False
    return True


async def _reserve_quota_or_notify(
    message: Message,
    repo: Repository,
    settings: Settings | None = None,
) -> tuple[bool, bool]:
    """Returns (allowed, quota_charged). Admins bypass quota with quota_charged=False."""
    assert message.from_user is not None
    uid = message.from_user.id
    if settings is not None and settings.is_admin(uid):
        return True, False
    reserved, _remaining = await repo.try_reserve_quota(uid)
    if not reserved:
        await message.answer(format_error_fa("QUOTA_EXCEEDED"), parse_mode="HTML")
        return False, False
    return True, True


async def _try_cache_or_singleflight(
    message: Message,
    repo: Repository,
    job_queue: JobQueue,
    *,
    cache_key: str | None,
    bypass_reason: str | None,
    source_type: str,
    source_domain: str,
    source_label: str,
    settings: Settings | None,
    singleflight: SingleflightRegistry | None,
    bot: Bot | None = None,
) -> tuple[bool, asyncio.Future[bool] | None]:
    """Returns (handled, leader_future). Handled=True means response already delivered/cancelled."""
    assert message.from_user is not None
    cache_enabled = settings.content_cache_enabled if settings is not None else False
    version = settings.content_cache_version if settings is not None else "v1"

    if not cache_enabled:
        return False, None
    if bypass_reason == "sensitive_url":
        logger.info("content_cache BYPASS (sensitive_url)")
        return False, None
    if not cache_key:
        return False, None

    cached = await repo.get_content_cache(cache_key, version)
    webapp_url = settings.safe_webapp_url if settings is not None else ""
    if cached is not None:
        await _deliver_cloned_cache_hit(
            message,
            repo,
            cache_key=cache_key,
            version=version,
            cache_row=cached,
            source_type=source_type,
            source_domain=source_domain,
            source_label=source_label,
            webapp_url=webapp_url,
            bot=bot,
        )
        return True, None

    if singleflight is None:
        logger.info("content_cache MISS key=%s", key_prefix(cache_key))
        return False, None

    is_leader, fut = await singleflight.try_acquire((cache_key, version))
    if is_leader:
        logger.info("content_cache MISS key=%s", key_prefix(cache_key))
        return False, fut

    logger.info("singleflight WAIT key=%s", key_prefix(cache_key))
    wait_job_id = await repo.create_job(
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        source_type=source_type,
        source_domain=source_domain,
        canonical_url_hash=None,
        source_label=source_label,
        quota_charged=False,
    )
    progress_msg = await message.answer(
        render_progress_text("TRANSCRIBING", 40.0, "waiting_shared"),
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(wait_job_id),
    )
    await repo.set_progress_message_id(wait_job_id, progress_msg.message_id)
    await track_message(repo, message.from_user.id, message.chat.id, progress_msg.message_id, "status")

    populated = await singleflight.wait_cancellable(
        fut, is_cancelled=lambda: job_queue.is_cancelled(wait_job_id)
    )
    if populated is None:
        return True, None
    if populated:
        cached_now = await repo.get_content_cache(cache_key, version)
        if cached_now is not None:
            await _deliver_cloned_cache_hit(
                message,
                repo,
                cache_key=cache_key,
                version=version,
                cache_row=cached_now,
                source_type=source_type,
                source_domain=source_domain,
                source_label=source_label,
                existing_job_id=wait_job_id,
                webapp_url=webapp_url,
                bot=bot,
            )
            return True, None

    # Leader failed/cancelled before populating cache: fall through cleanly to normal processing.
    await repo.cancel_job_atomic(wait_job_id, message.from_user.id)
    return False, None


@router.message(F.audio | F.voice | F.video | F.video_note | F.document)
async def handle_upload(
    message: Message,
    bot: Bot,
    repo: Repository,
    job_queue: JobQueue,
    cooldown: UserCooldownLimiter,
    settings: Settings,
    singleflight: SingleflightRegistry | None = None,
) -> None:
    if message.from_user is None:
        return
    extracted = _extract_upload(message)
    if extracted is None:
        await message.answer(format_error_fa("INVALID_MEDIA"), parse_mode="HTML")
        return
    file_id, file_unique_id, file_size, display_name = extracted

    limit_mb = settings.max_upload_mb
    if file_size is not None and file_size > limit_mb * 1024 * 1024:
        code = "TOO_LARGE_URL" if settings.telegram_use_local_api else "TOO_LARGE_PUBLIC_API"
        await message.answer(format_error_fa(code), parse_mode="HTML")
        return

    if not await _check_pre_quota_gates(message, repo, cooldown, settings):
        return

    cache_key = make_telegram_cache_key(file_unique_id)
    handled, sf_fut = await _try_cache_or_singleflight(
        message,
        repo,
        job_queue,
        cache_key=cache_key,
        bypass_reason=None,
        source_type="upload",
        source_domain="telegram_upload",
        source_label=display_name,
        settings=settings,
        singleflight=singleflight,
        bot=bot,
    )
    if handled:
        return

    allowed, charged = await _reserve_quota_or_notify(message, repo, settings)
    if not allowed:
        if sf_fut is not None and singleflight is not None and cache_key is not None:
            await singleflight.resolve(
                (cache_key, settings.content_cache_version), sf_fut, populated=False
            )
        return

    mode = await repo.get_clean_chat_mode(message.from_user.id)
    if mode == "smart":
        await clear_by_role(bot, repo, message.from_user.id, message.chat.id, ARTIFACT_ROLES)
    await clear_by_role(bot, repo, message.from_user.id, message.chat.id, ("status",))

    job_id = await repo.create_job(
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        source_type="upload",
        source_domain="telegram_upload",
        canonical_url_hash=None,
        source_label=display_name,
        quota_charged=charged,
        telegram_file_id=file_id,
    )
    progress_msg = await message.answer(
        render_progress_text("QUEUED"),
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(job_id),
    )
    await repo.set_progress_message_id(job_id, progress_msg.message_id)
    await track_message(repo, message.from_user.id, message.chat.id, progress_msg.message_id, "status")

    async def _fetcher(job_dir):
        return await fetch_telegram_file(
            bot=bot,
            file_id=file_id,
            file_size_hint=file_size,
            display_name=display_name,
            job_dir=job_dir,
            use_local_api=settings.telegram_use_local_api,
            local_bot_api_data_root=settings.local_bot_api_data_root,
            max_upload_public_mb=settings.max_upload_public_mb,
            max_upload_local_mb=settings.max_upload_local_mb,
        )

    item = PipelineJobInput(
        job_id=job_id,
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        source_type="upload",
        is_public_url=False,
        upload_fetcher=_fetcher,
        title_hint=display_name,
        content_cache_key=cache_key if settings.content_cache_enabled else None,
        singleflight_future=sf_fut,
    )
    if not job_queue.enqueue(item):
        if sf_fut is not None and singleflight is not None and cache_key is not None:
            await singleflight.resolve(
                (cache_key, settings.content_cache_version), sf_fut, populated=False
            )
        await repo.update_job_state(job_id, "FAILED", error_code="QUEUE_FULL")
        if charged:
            await repo.refund_quota(message.from_user.id)
        await progress_msg.edit_text(format_error_fa("QUEUE_FULL"), parse_mode="HTML")


@router.message(F.text)
async def handle_text_url(
    message: Message,
    repo: Repository,
    job_queue: JobQueue,
    cooldown: UserCooldownLimiter,
    settings: Settings | None = None,
    singleflight: SingleflightRegistry | None = None,
    bot: Bot | None = None,
) -> None:
    if message.from_user is None:
        return
    url = _extract_first_url(message.text)
    if not url:
        await message.answer(format_error_fa("INVALID_URL"), parse_mode="HTML")
        return

    try:
        parsed = validate_and_parse_url(url)
    except UrlPolicyError as exc:
        kb = build_back_home_keyboard() if exc.code == "YOUTUBE_UNSUPPORTED" else None
        await message.answer(format_error_fa(exc.code), parse_mode="HTML", reply_markup=kb)
        return

    if not await _check_pre_quota_gates(message, repo, cooldown, settings):
        return

    cache_key, bypass_reason = make_url_cache_key(parsed.raw)
    safe_label = redact_url_for_log(parsed.raw)
    handled, sf_fut = await _try_cache_or_singleflight(
        message,
        repo,
        job_queue,
        cache_key=cache_key,
        bypass_reason=bypass_reason,
        source_type="url",
        source_domain=parsed.hostname,
        source_label=safe_label,
        settings=settings,
        singleflight=singleflight,
        bot=bot,
    )
    if handled:
        return

    version = settings.content_cache_version if settings is not None else "v1"
    allowed, charged = await _reserve_quota_or_notify(message, repo, settings)
    if not allowed:
        if sf_fut is not None and singleflight is not None and cache_key is not None:
            await singleflight.resolve((cache_key, version), sf_fut, populated=False)
        return

    if bot is not None:
        mode = await repo.get_clean_chat_mode(message.from_user.id)
        if mode == "smart":
            await clear_by_role(bot, repo, message.from_user.id, message.chat.id, ARTIFACT_ROLES)
        await clear_by_role(bot, repo, message.from_user.id, message.chat.id, ("status",))

    _canon, url_hash = canonicalize_url(parsed.raw)
    is_public = bypass_reason is None
    job_id = await repo.create_job(
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        source_type="url",
        source_domain=parsed.hostname,
        canonical_url_hash=url_hash if is_public else None,
        source_label=safe_label,
        quota_charged=charged,
    )
    progress_msg = await message.answer(
        render_progress_text("QUEUED"),
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(job_id),
    )
    await repo.set_progress_message_id(job_id, progress_msg.message_id)
    await track_message(repo, message.from_user.id, message.chat.id, progress_msg.message_id, "status")

    item = PipelineJobInput(
        job_id=job_id,
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        source_type="url",
        url=parsed.raw,
        canonical_url_hash=url_hash if is_public else None,
        is_public_url=is_public,
        content_cache_key=(
            cache_key
            if (settings is not None and settings.content_cache_enabled and is_public)
            else None
        ),
        singleflight_future=sf_fut,
    )
    if not job_queue.enqueue(item):
        if sf_fut is not None and singleflight is not None and cache_key is not None:
            await singleflight.resolve((cache_key, version), sf_fut, populated=False)
        await repo.update_job_state(job_id, "FAILED", error_code="QUEUE_FULL")
        if charged:
            await repo.refund_quota(message.from_user.id)
        await progress_msg.edit_text(format_error_fa("QUEUE_FULL"), parse_mode="HTML")
