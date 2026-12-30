"""Lectra bot entrypoint: config, DB migrate, crash recovery, worker pool, and polling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeDefault, MenuButtonCommands
from aiohttp import web

from lectra.asr.base import STTAdapter
from lectra.asr.faster_whisper_adapter import FasterWhisperAdapter
from lectra.asr.groq_whisper_adapter import AutoFallbackSTTAdapter, GroqWhisperAdapter
from lectra.asr.tinyasr_adapter import TinyASRAdapter
from lectra.bot import export_handlers, menu_handlers, search_handlers, study_handlers
from lectra.bot.chat_cleaner import clear_by_role, replace_panel, start_sweeper
from lectra.bot.handlers import admin, artifacts, ingest, start
from lectra.bot.keyboards import build_result_keyboard
from lectra.bot.messages_fa import format_error_fa
from lectra.bot.middlewares import UserContextMiddleware
from lectra.bot.progress import ProgressEditor
from lectra.bot.search_handlers import SearchPromptStore
from lectra.bot.study_sessions import StudySessionStore
from lectra.cache.content_cache import SingleflightRegistry
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.formatter import RLM, format_duration_fa, format_html_summary
from lectra.ingestion.ffmpeg_norm import FFmpegNormalizer
from lectra.ingestion.ytdlp_resolver import YtDlpResolver
from lectra.llm.router import LLMRouter, build_providers_from_settings
from lectra.security.file_check import sweep_orphan_tmp_dirs
from lectra.security.rate_limit import UserCooldownLimiter
from lectra.security.url_policy import should_use_outbound_proxy
from lectra.worker.pipeline import LecturePipeline, PipelineJobInput, PipelineJobResult
from lectra.worker.queue import JobQueue

logger = logging.getLogger("lectra")

BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand(command="start", description="شروع و منوی اصلی"),
    BotCommand(command="menu", description="باز کردن منوی تعاملی"),
    BotCommand(command="search", description="جستجو در همه جزوه‌ها"),
    BotCommand(command="quota", description="وضعیت سهمیه و آمار من"),
    BotCommand(command="history", description="تاریخچه جزوه‌ها"),
    BotCommand(command="help", description="راهنمای استفاده و پلتفرم‌ها"),
)


async def register_bot_commands(bot: Bot) -> None:
    """Registers the native Telegram slash command menu with Persian descriptions."""
    try:
        await bot.set_my_commands(list(BOT_COMMANDS), scope=BotCommandScopeDefault())
    except TelegramAPIError as exc:
        logger.warning("Could not register bot commands: %s", exc)


async def register_chat_menu_button(bot: Bot) -> None:
    """Resets Telegram's chat input menu button to the compact commands icon."""
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except TelegramAPIError as exc:
        logger.warning("Could not set chat menu button: %s", exc)


def parse_health_port(raw: str | None) -> int | None:
    """Parses PORT env var strictly into 1..65535; returns None when unset or invalid."""
    if raw is None or not raw.strip():
        return None
    try:
        port = int(raw.strip())
    except ValueError:
        logger.warning("Ignoring invalid PORT value: %r", raw)
        return None
    if not (1 <= port <= 65535):
        logger.warning("Ignoring out-of-range PORT value: %d", port)
        return None
    return port


def build_health_app() -> web.Application:
    async def _health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"}, status=200)

    app = web.Application()
    app.router.add_get("/health", _health)
    app.router.add_get("/", _health)
    return app


async def start_health_server(port: int, *, host: str = "0.0.0.0") -> web.AppRunner:
    """Starts a lightweight asyncio HTTP health server on the active event loop."""
    runner = web.AppRunner(build_health_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    logger.info("Health server listening on %s:%d", host, port)
    return runner


def _build_groq_adapter(settings: Settings) -> GroqWhisperAdapter:
    proxy = settings.outbound_proxy_url.strip()
    groq_proxy = (
        proxy
        if proxy and should_use_outbound_proxy("api.groq.com", settings.outbound_proxy_domain_tuple)
        else ""
    )
    return GroqWhisperAdapter(
        api_key=settings.groq_api_key,
        model_name=settings.groq_whisper_model,
        bitrate=settings.groq_whisper_bitrate,
        max_upload_mb=settings.groq_whisper_max_mb,
        chunk_concurrency=settings.groq_whisper_chunk_concurrency,
        proxy_url=groq_proxy,
    )


def build_asr_adapter(settings: Settings) -> STTAdapter:
    backend = settings.asr_backend.strip().lower()
    local_tinyasr = TinyASRAdapter(
        bin_path=settings.tinyasr_bin,
        model_dir=settings.model_dir,
        asr_pack=settings.tinyasr_asr_pack,
        threads=settings.tinyasr_threads,
        chunk_sec=settings.tinyasr_chunk_sec,
        timeout_sec=settings.asr_timeout_sec,
    )
    if backend == "faster_whisper":
        return FasterWhisperAdapter(
            model_size=settings.faster_whisper_model,
            threads=settings.tinyasr_threads,
        )
    if backend in {"tinyasr", "tinyasr_cli"}:
        return local_tinyasr
    if backend == "groq":
        if not settings.groq_api_key.strip():
            logger.warning("ASR_BACKEND=groq but GROQ_API_KEY missing; using local tinyasr-cli")
            return local_tinyasr
        return _build_groq_adapter(settings)
    if settings.groq_api_key.strip():
        return AutoFallbackSTTAdapter(_build_groq_adapter(settings), local_tinyasr)
    return local_tinyasr


def build_bot_session(settings: Settings) -> AiohttpSession:
    if settings.telegram_use_local_api:
        api = TelegramAPIServer.from_base(settings.telegram_local_api_url, is_local=True)
        return AiohttpSession(api=api)
    proxy = settings.outbound_proxy_url.strip()
    if proxy and should_use_outbound_proxy("api.telegram.org", settings.outbound_proxy_domain_tuple):
        return AiohttpSession(proxy=proxy)
    return AiohttpSession()


async def run() -> None:
    settings = Settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not settings.telegram_bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is required in environment / .env")

    repo = Repository(settings.database_path)
    await repo.init()

    # Boot hygiene: clean orphaned temp files and recover interrupted jobs
    removed_tmp = sweep_orphan_tmp_dirs(settings.tmp_dir, max_age_min=0)
    stale_jobs = await repo.recover_stale_jobs()
    logger.info("Startup hygiene: cleaned %d temp entries, recovered %d stale jobs", removed_tmp, len(stale_jobs))

    bot = Bot(token=settings.telegram_bot_token, session=build_bot_session(settings))

    for stale in stale_jobs:
        try:
            await bot.send_message(
                chat_id=int(stale["chat_id"]),
                text=format_error_fa("SERVER_RESTARTED"),
                parse_mode="HTML",
            )
        except Exception:  # noqa: BLE001 - best-effort startup notification
            logger.debug("Could not notify stale job %s", stale["id"])

    providers = build_providers_from_settings(settings)
    if not providers:
        logger.warning("No LLM providers configured; bot will run in transcript-only mode.")

    llm_router = LLMRouter(
        providers,
        max_retries=settings.llm_max_retries,
        chunk_target_tokens=settings.llm_chunk_target_tokens,
        fallback_chunk_target_tokens=settings.llm_fallback_chunk_target_tokens,
        freemodel_chunk_target_tokens=settings.freemodel_chunk_target_tokens,
        chunk_overlap_tokens=settings.llm_chunk_overlap_tokens,
        max_concurrency=settings.llm_max_concurrency,
        cooldown_sec=settings.llm_rate_limit_cooldown_sec,
        groq_pacing_sec=settings.llm_groq_pacing_sec,
    )
    resolver = YtDlpResolver(
        max_duration_sec=settings.max_duration_sec,
        max_filesize_mb=settings.max_url_filesize_mb,
        outbound_proxy_url=settings.outbound_proxy_url,
        outbound_proxy_domains=settings.outbound_proxy_domain_tuple,
        allow_vpn_fake_ip=settings.allow_vpn_fake_ip,
        concurrent_fragments=settings.ytdlp_concurrent_fragments,
    )
    normalizer = FFmpegNormalizer(
        max_duration_sec=settings.max_duration_sec,
        max_wav_size_mb=settings.max_wav_size_mb,
    )
    asr = build_asr_adapter(settings)
    singleflight = SingleflightRegistry()
    pipeline = LecturePipeline(
        repo=repo,
        resolver=resolver,
        normalizer=normalizer,
        asr=asr,
        llm_router=llm_router,
        tmp_root=settings.tmp_dir,
        max_concurrent_jobs=settings.effective_concurrency,
        content_cache_enabled=settings.content_cache_enabled,
        content_cache_version=settings.content_cache_version,
        singleflight=singleflight,
        pricing_overrides=settings.parsed_llm_pricing,
    )
    editors: dict[int, ProgressEditor] = {}

    def _status_factory(item: PipelineJobInput):
        async def _cb(state: str, pct: float, detail: str) -> None:
            if job_queue.is_cancelled(item.job_id):
                return
            editor = editors.get(item.job_id)
            if editor is None:
                job_row = await repo.get_job(item.job_id)
                if job_queue.is_cancelled(item.job_id):
                    return
                if job_row and job_row.get("progress_message_id"):
                    editor = ProgressEditor(
                        bot=bot,
                        chat_id=item.chat_id,
                        message_id=int(job_row["progress_message_id"]),
                        job_id=item.job_id,
                        is_cancelled=lambda jid=item.job_id: job_queue.is_cancelled(jid),
                    )
                    editors[item.job_id] = editor
            if editor is not None:
                await editor.update(state, pct, detail)

        return _cb

    async def _on_result(item: PipelineJobInput, result: PipelineJobResult) -> None:
        editors.pop(item.job_id, None)
        if job_queue.is_cancelled(item.job_id) or result.state == "CANCELLED":
            return
        if result.state == "FAILED":
            await clear_by_role(bot, repo, item.user_id, item.chat_id, ("status",))
            await bot.send_message(
                chat_id=item.chat_id,
                text=format_error_fa(result.error_code),
                parse_mode="HTML",
            )
            return
        if result.state != "COMPLETED" or result.transcript_id is None:
            return

        kb = build_result_keyboard(
            result.job_id,
            result.detected_lang or "fa",
            result.has_llm_artifacts,
            webapp_url=settings.safe_webapp_url,
        )
        mode = await repo.get_clean_chat_mode(item.user_id)
        if result.has_llm_artifacts and result.key_points_json is not None:
            msg_html = format_html_summary(
                result.key_points_json,
                detected_lang=result.detected_lang or "fa",
                duration_sec=result.duration_sec,
                cache_hit_level=result.cache_hit_level,
                compact=True,
            )
        else:
            dur = format_duration_fa(result.duration_sec)
            msg_html = f"{RLM}⏱ مدت: {dur}\n{format_error_fa('LLM_UNAVAILABLE')}"

        await replace_panel(
            bot,
            repo,
            item.user_id,
            item.chat_id,
            msg_html,
            kb,
            clear_status=True,
            clear_ephemeral=(mode == "smart"),
        )

    job_queue = JobQueue(
        pipeline,
        worker_count=max(2, settings.effective_concurrency + 1),
        on_result=_on_result,
        status_factory=_status_factory,
    )
    job_queue.start()
    sweeper_task = start_sweeper(bot, repo)

    cooldown = UserCooldownLimiter(cooldown_sec=settings.user_cooldown_sec)
    qa_cooldown = UserCooldownLimiter(cooldown_sec=5.0)
    study_sessions = StudySessionStore(ttl_sec=1800.0, max_turns=3)
    search_prompts = SearchPromptStore(ttl_sec=300.0)
    dp = Dispatcher()
    mw = UserContextMiddleware(
        repo,
        default_quota=settings.weekly_quota_default,
        admin_ids=settings.admin_user_id_set,
    )
    dp.message.middleware(mw)
    dp.callback_query.middleware(mw)
    dp.include_router(start.router)
    dp.include_router(admin.router)
    dp.include_router(menu_handlers.router)
    dp.include_router(search_handlers.router)
    dp.include_router(study_handlers.router)
    dp.include_router(export_handlers.router)
    dp.include_router(ingest.router)
    dp.include_router(artifacts.router)

    await register_bot_commands(bot)
    await register_chat_menu_button(bot)

    health_runner: web.AppRunner | None = None
    health_port = parse_health_port(os.getenv("PORT"))
    if health_port is not None:
        health_runner = await start_health_server(health_port)

    try:
        await dp.start_polling(
            bot,
            repo=repo,
            job_queue=job_queue,
            pipeline=pipeline,
            cooldown=cooldown,
            qa_cooldown=qa_cooldown,
            study_sessions=study_sessions,
            search_prompts=search_prompts,
            llm_router=llm_router,
            settings=settings,
            editors=editors,
            singleflight=singleflight,
        )
    finally:
        if health_runner is not None:
            with contextlib.suppress(Exception):
                await health_runner.cleanup()
        sweeper_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sweeper_task
        await job_queue.stop()
        await bot.session.close()
        await repo.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
