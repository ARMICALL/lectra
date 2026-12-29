"""Safe Telegram upload fetcher supporting both public Bot API and --local volume mode."""

from __future__ import annotations

import shutil
from pathlib import Path

from aiogram import Bot

from lectra.ingestion.models import IngestionError, ResolvedMedia
from lectra.security.file_check import (
    FileSecurityError,
    ensure_within_root,
    sanitize_display_filename,
    validate_media_magic_bytes,
)


async def fetch_telegram_file(
    *,
    bot: Bot,
    file_id: str,
    file_size_hint: int | None,
    display_name: str | None,
    job_dir: Path,
    use_local_api: bool,
    local_bot_api_data_root: Path,
    max_upload_public_mb: int = 20,
    max_upload_local_mb: int = 200,
) -> ResolvedMedia:
    limit_mb = max_upload_local_mb if use_local_api else max_upload_public_mb
    limit_bytes = limit_mb * 1024 * 1024
    err_code = "TOO_LARGE_URL" if use_local_api else "TOO_LARGE_PUBLIC_API"

    if file_size_hint is not None and file_size_hint > limit_bytes:
        raise IngestionError(err_code, f"Upload exceeds {limit_mb} MB limit")

    job_dir.mkdir(parents=True, exist_ok=True)
    safe_label = sanitize_display_filename(display_name, fallback="upload_media")
    dest_path = job_dir / "upload_source.bin"

    try:
        tg_file = await bot.get_file(file_id)
    except Exception as exc:
        msg = str(exc).lower()
        if "file is too big" in msg:
            raise IngestionError(err_code, "Telegram Bot API rejected oversized file") from exc
        raise IngestionError("FETCH_FAILED", "Could not retrieve uploaded file metadata", retryable=True) from exc

    if tg_file.file_size is not None and tg_file.file_size > limit_bytes:
        raise IngestionError(err_code, f"Upload exceeds {limit_mb} MB limit")
    if not tg_file.file_path:
        raise IngestionError("FETCH_FAILED", "Telegram did not return a file path")

    if use_local_api:
        # In --local mode, file_path is a host path inside the shared Bot API volume.
        try:
            src_path = ensure_within_root(Path(tg_file.file_path), local_bot_api_data_root)
        except FileSecurityError as exc:
            raise IngestionError("INVALID_MEDIA", "Invalid local Bot API file path") from exc
        if src_path.stat().st_size > limit_bytes:
            raise IngestionError(err_code, f"Upload exceeds {limit_mb} MB limit")
        with src_path.open("rb") as src, dest_path.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
    else:
        await bot.download_file(tg_file.file_path, destination=dest_path)
        if dest_path.stat().st_size > limit_bytes:
            dest_path.unlink(missing_ok=True)
            raise IngestionError(err_code, f"Upload exceeds {limit_mb} MB limit")

    try:
        validate_media_magic_bytes(dest_path)
    except FileSecurityError as exc:
        dest_path.unlink(missing_ok=True)
        raise IngestionError("INVALID_MEDIA", exc.message) from exc

    return ResolvedMedia(
        local_path=dest_path,
        title=safe_label,
        duration_sec=None,
        source_domain="telegram_upload",
        is_public_url=False,
    )
