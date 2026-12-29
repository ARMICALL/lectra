"""Handlers for incoming lecture URLs and direct audio/video/voice uploads."""

from __future__ import annotations

import re

from aiogram import Bot, F, Router
from aiogram.types import Message

from lectra.bot.keyboards import build_cancel_keyboard
from lectra.bot.menu_keyboards import build_back_home_keyboard
from lectra.bot.messages_fa import format_error_fa, render_progress_text
from lectra.config import Settings
from lectra.db.repository import Repository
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


def _extract_upload(message: Message) -> tuple[str, int | None, str] | None:
    if message.audio:
        return (
            message.audio.file_id,
            message.audio.file_size,
            sanitize_display_filename(message.audio.file_name or "audio.mp3"),
        )
    if message.voice:
        return (message.voice.file_id, message.voice.file_size, "voice.ogg")
    if message.video:
        return (
            message.video.file_id,
            message.video.file_size,
            sanitize_display_filename(message.video.file_name or "video.mp4"),
        )
    if message.video_note:
        return (message.video_note.file_id, message.video_note.file_size, "video_note.mp4")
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
                message.document.file_size,
                sanitize_display_filename(message.document.file_name or "lecture.bin"),
            )
    return None


async def _check_user_gates(
    message: Message,
    repo: Repository,
    cooldown: UserCooldownLimiter,
) -> bool:
    assert message.from_user is not None
    uid = message.from_user.id
    if await repo.has_active_job(uid):
        await message.answer(format_error_fa("ACTIVE_JOB_EXISTS"), parse_mode="HTML")
        return False
    wait = cooldown.check_and_mark(uid)
    if wait > 0:
        await message.answer(format_error_fa("RATE_LIMITED"), parse_mode="HTML")
        return False
    reserved, _remaining = await repo.try_reserve_quota(uid)
    if not reserved:
        await message.answer(format_error_fa("QUOTA_EXCEEDED"), parse_mode="HTML")
        return False
    return True


@router.message(F.audio | F.voice | F.video | F.video_note | F.document)
async def handle_upload(
    message: Message,
    bot: Bot,
    repo: Repository,
    job_queue: JobQueue,
    cooldown: UserCooldownLimiter,
    settings: Settings,
) -> None:
    if message.from_user is None:
        return
    extracted = _extract_upload(message)
    if extracted is None:
        await message.answer(format_error_fa("INVALID_MEDIA"), parse_mode="HTML")
        return
    file_id, file_size, display_name = extracted

    limit_mb = settings.max_upload_mb
    if file_size is not None and file_size > limit_mb * 1024 * 1024:
        code = "TOO_LARGE_URL" if settings.telegram_use_local_api else "TOO_LARGE_PUBLIC_API"
        await message.answer(format_error_fa(code), parse_mode="HTML")
        return

    if not await _check_user_gates(message, repo, cooldown):
        return

    job_id = await repo.create_job(
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        source_type="upload",
        source_domain="telegram_upload",
        canonical_url_hash=None,
        source_label=display_name,
        quota_charged=True,
        telegram_file_id=file_id,
    )
    progress_msg = await message.answer(
        render_progress_text("QUEUED"),
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(job_id),
    )
    await repo.set_progress_message_id(job_id, progress_msg.message_id)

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
    )
    if not job_queue.enqueue(item):
        await repo.update_job_state(job_id, "FAILED", error_code="QUEUE_FULL")
        await repo.refund_quota(message.from_user.id)
        await progress_msg.edit_text(format_error_fa("QUEUE_FULL"), parse_mode="HTML")


@router.message(F.text)
async def handle_text_url(
    message: Message,
    repo: Repository,
    job_queue: JobQueue,
    cooldown: UserCooldownLimiter,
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

    if not await _check_user_gates(message, repo, cooldown):
        return

    _canon, url_hash = canonicalize_url(parsed.raw)
    safe_label = redact_url_for_log(parsed.raw)
    job_id = await repo.create_job(
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        source_type="url",
        source_domain=parsed.hostname,
        canonical_url_hash=url_hash,
        source_label=safe_label,
        quota_charged=True,
    )
    progress_msg = await message.answer(
        render_progress_text("QUEUED"),
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(job_id),
    )
    await repo.set_progress_message_id(job_id, progress_msg.message_id)

    item = PipelineJobInput(
        job_id=job_id,
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        source_type="url",
        url=parsed.raw,
        canonical_url_hash=url_hash,
        is_public_url=True,
    )
    if not job_queue.enqueue(item):
        await repo.update_job_state(job_id, "FAILED", error_code="QUEUE_FULL")
        await repo.refund_quota(message.from_user.id)
        await progress_msg.edit_text(format_error_fa("QUEUE_FULL"), parse_mode="HTML")
