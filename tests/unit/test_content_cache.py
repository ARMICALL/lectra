"""Unit & integration tests for shared content_cache, Copy-on-Hit, quota, and Singleflight."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from lectra.asr.base import TranscriptResult, TranscriptSegment
from lectra.bot.handlers.ingest import handle_text_url, handle_upload
from lectra.cache.content_cache import (
    SingleflightRegistry,
    is_sensitive_url,
    make_telegram_cache_key,
    make_url_cache_key,
)
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.ingestion.models import ResolvedMedia
from lectra.llm.providers import MockLLMProvider
from lectra.llm.router import LLMRouter
from lectra.security.rate_limit import UserCooldownLimiter
from lectra.worker.pipeline import LecturePipeline, PipelineJobInput
from lectra.worker.queue import JobQueue


def _make_url_msg(user_id: int, url: str) -> MagicMock:
    m = MagicMock()
    m.from_user = MagicMock(id=user_id)
    m.chat = MagicMock(id=user_id)
    m.text = url
    status = MagicMock(message_id=10, edit_text=AsyncMock())
    m.answer = AsyncMock(return_value=status)
    return m


def _make_audio_msg(user_id: int, file_id: str, unique_id: str, size: int = 1024) -> MagicMock:
    m = MagicMock()
    m.from_user = MagicMock(id=user_id)
    m.chat = MagicMock(id=user_id)
    m.audio = MagicMock(file_id=file_id, file_unique_id=unique_id, file_size=size, file_name="lec.mp3")
    m.voice = None
    m.video = None
    m.video_note = None
    m.document = None
    status = MagicMock(message_id=11, edit_text=AsyncMock())
    m.answer = AsyncMock(return_value=status)
    return m


def test_url_canonicalization_and_sensitive_bypass():
    k1, b1 = make_url_cache_key("HTTPS://Example.COM/course/lec1?utm_source=tg&b=2&a=1#frag")
    k2, b2 = make_url_cache_key("https://example.com/course/lec1?a=1&b=2&fbclid=xyz&t=42&si=9")
    assert b1 is None and b2 is None
    assert k1 is not None and k1.startswith("url:") and k1 == k2

    assert make_telegram_cache_key("AgAD_uniq_123") == "tg:AgAD_uniq_123"
    assert make_telegram_cache_key("") is None

    for sensitive in (
        "https://user:pass@lms.uni.ac.ir/video.mp4",
        "https://lms.uni.ac.ir/video.mp4?token=abc",
        "https://cdn.example.com/v.mp4?X-Amz-Signature=deadbeef",
        "https://cdn.example.com/v.mp4?X-Goog-Signature=1234",
        "https://lms.uni.ac.ir/v.mp4?jwt=eyJ...",
        "https://lms.uni.ac.ir/v.mp4?sig=99&Expires=123",
        "https://lms.uni.ac.ir/v.mp4?password=secret",
    ):
        assert is_sensitive_url(sensitive) is True
        ck, reason = make_url_cache_key(sensitive)
        assert ck is None and reason == "sensitive_url"


@pytest.mark.asyncio
async def test_copy_on_hit_isolation_zero_quota_and_delete(tmp_path: Path, caplog):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "alice", "Alice", default_quota=1)
        await repo.upsert_user(2, "bob", "Bob", default_quota=1)
        # Exhaust Bob's quota completely! Cache hit MUST still succeed with 0 quota deducted.
        ok_bob, rem_bob = await repo.try_reserve_quota(2)
        assert ok_bob is True and rem_bob == 0

        ck = make_telegram_cache_key("AgAD_SHARED_UNIQUE")
        assert ck is not None
        await repo.upsert_content_cache(
            cache_key=ck,
            pipeline_version="v1",
            source_title="Shared Algorithms",
            duration_sec=300.0,
            language="fa",
            transcript_text="توضیح کامل درباره الگوریتم دایکسترا",
            transcript_json='[{"id":0,"start_sec":0,"end_sec":10,"text":"توضیح کامل درباره الگوریتم دایکسترا"}]',
            summary_json='{"key_points":{"title_fa":"Shared Algorithms","executive_summary_fa":"خلاصه","sections":[]},"quiz":{"title_fa":"Q","questions":[{"question":"S?","options":["1","2","3","4"],"correct_option_id":0,"explanation":"E"}]}}',
        )

        # User 2 sends same file_unique_id with 0 quota remaining -> FREE cache hit!
        msg_bob = _make_audio_msg(2, "bob_file_id", "AgAD_SHARED_UNIQUE")
        bot_bob = MagicMock()
        bot_bob.delete_message = AsyncMock()
        bot_bob.send_message = AsyncMock(return_value=SimpleNamespace(message_id=201))
        cfg = Settings(content_cache_enabled=True, content_cache_version="v1")
        with caplog.at_level("INFO"):
            await handle_upload(
                msg_bob,
                bot_bob,
                repo,
                JobQueue(MagicMock()),
                UserCooldownLimiter(0.0),
                cfg,
            )
        assert any("content_cache HIT" in r.getMessage() for r in caplog.records)
        assert "از حافظه" in bot_bob.send_message.await_args.kwargs["text"]
        assert int((await repo.get_user(2))["weekly_used"]) == 1  # unchanged!

        # User 1 also gets independent Copy-on-Hit clone
        msg_alice = _make_audio_msg(1, "alice_file_id", "AgAD_SHARED_UNIQUE")
        bot_alice = MagicMock()
        bot_alice.delete_message = AsyncMock()
        bot_alice.send_message = AsyncMock(return_value=SimpleNamespace(message_id=202))
        await handle_upload(
            msg_alice,
            bot_alice,
            repo,
            JobQueue(MagicMock()),
            UserCooldownLimiter(0.0),
            cfg,
        )
        alice_jobs, _ = await repo.list_user_completed_jobs(1)
        bob_jobs, _ = await repo.list_user_completed_jobs(2)
        assert len(alice_jobs) == 1 and len(bob_jobs) == 1
        assert alice_jobs[0]["id"] != bob_jobs[0]["id"]
        assert alice_jobs[0]["transcript_id"] != bob_jobs[0]["transcript_id"]
        assert bool(bob_jobs[0]["has_quiz"]) is True

        # Deleting Bob's cloned lecture MUST NOT affect Alice's lecture, FTS5, or content_cache
        assert await repo.delete_user_job(2, int(bob_jobs[0]["id"])) is True
        assert await repo.search_user_lectures(2, "دایکسترا") == []
        assert len(await repo.search_user_lectures(1, "دایکسترا")) == 1
        assert await repo.get_content_cache(ck, "v1") is not None
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_sensitive_url_bypasses_cache_and_charges_quota(tmp_path: Path, caplog):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(10, "u10", "U10", default_quota=2)
        queue = MagicMock(enqueue=MagicMock(return_value=True))
        cfg = Settings(content_cache_enabled=True, content_cache_version="v1")
        msg = _make_url_msg(10, "https://cdn.example.com/private.mp4?token=SECRET123")
        with caplog.at_level("INFO"):
            await handle_text_url(msg, repo, queue, UserCooldownLimiter(0.0), cfg, SingleflightRegistry())
        assert any("BYPASS (sensitive_url)" in r.getMessage() for r in caplog.records)
        assert "SECRET123" not in caplog.text
        assert int((await repo.get_user(10))["weekly_used"]) == 1
        enqueued_item = queue.enqueue.call_args.args[0]
        assert enqueued_item.content_cache_key is None
        assert enqueued_item.is_public_url is False
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_singleflight_runs_asr_and_llm_once_for_concurrent_users(tmp_path: Path, caplog):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "a", "A", default_quota=2)
        await repo.upsert_user(2, "b", "B", default_quota=1)
        # Exhaust User 2 quota to prove waiter receives free Copy-on-Hit clone
        await repo.try_reserve_quota(2)

        raw_file = tmp_path / "src.mp3"
        raw_file.write_bytes(b"ID3" + b"\x00" * 40)
        resolver = SimpleNamespace(
            resolve_and_download=AsyncMock(
                return_value=ResolvedMedia(
                    local_path=raw_file,
                    title="Live Class",
                    duration_sec=20.0,
                    source_domain="aparat.com",
                    is_public_url=True,
                )
            )
        )

        async def _norm(src: Path, dst: Path) -> float:
            dst.write_bytes(b"RIFF" + b"\x00" * 64)
            return 20.0

        asr_spy = AsyncMock(
            return_value=TranscriptResult(
                detected_lang="fa",
                duration_sec=20.0,
                text="مبحث بازگشت",
                segments=[TranscriptSegment(id=0, start_sec=0.0, end_sec=10.0, text="مبحث بازگشت")],
                word_count=2,
                processing_ms=5,
                asr_backend="mock",
                asr_model="mock-v1",
            )
        )

        async def _slow_transcribe(wav_path: Path, on_progress=None):
            await asyncio.sleep(0.15)
            return await asr_spy(wav_path)

        asr = SimpleNamespace(backend_name="mock", model_name="mock-v1", transcribe=_slow_transcribe)
        sf = SingleflightRegistry()
        pipeline = LecturePipeline(
            repo=repo,
            resolver=resolver,
            normalizer=SimpleNamespace(normalize_to_wav=_norm),
            asr=asr,
            llm_router=LLMRouter([MockLLMProvider()], max_retries=0),
            tmp_root=tmp_path / "tmp",
            content_cache_enabled=True,
            content_cache_version="v1",
            singleflight=sf,
        )
        queue = JobQueue(pipeline, worker_count=2)
        queue.start()
        cfg = Settings(content_cache_enabled=True, content_cache_version="v1")
        url = "https://www.aparat.com/v/SfTest123"
        try:
            m1 = _make_url_msg(1, url)
            m2 = _make_url_msg(2, url)
            with caplog.at_level("INFO"):
                # Launch leader first so it registers in Singleflight, then concurrent waiter
                t1 = asyncio.create_task(
                    handle_text_url(m1, repo, queue, UserCooldownLimiter(0.0), cfg, sf)
                )
                await asyncio.sleep(0.02)
                t2 = asyncio.create_task(
                    handle_text_url(m2, repo, queue, UserCooldownLimiter(0.0), cfg, sf)
                )
                await asyncio.gather(t1, t2)

            assert asr_spy.await_count == 1
            assert any("singleflight WAIT" in r.getMessage() for r in caplog.records)
            assert any("content_cache HIT" in r.getMessage() for r in caplog.records)
            # Leader paid 1 quota, waiter paid 0!
            assert int((await repo.get_user(1))["weekly_used"]) == 1
            assert int((await repo.get_user(2))["weekly_used"]) == 1
            assert len((await repo.list_user_completed_jobs(2))[0]) == 1
        finally:
            await queue.stop()
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_singleflight_waiter_cancels_promptly():
    sf = SingleflightRegistry()
    is_leader, fut = await sf.try_acquire(("url:x", "v1"))
    assert is_leader is True
    cancelled = [False]

    async def _cancel_soon():
        await asyncio.sleep(0.05)
        cancelled[0] = True

    asyncio.create_task(_cancel_soon())
    result = await sf.wait_cancellable(fut, is_cancelled=lambda: cancelled[0], poll_sec=0.02)
    assert result is None
    await sf.resolve(("url:x", "v1"), fut, populated=False)


def test_pipeline_input_accepts_cache_key_field():
    item = PipelineJobInput(
        job_id=1, user_id=1, chat_id=1, source_type="url", content_cache_key="url:abc"
    )
    assert item.content_cache_key == "url:abc"
