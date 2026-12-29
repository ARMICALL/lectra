import asyncio
import logging
from pathlib import Path

import pytest

from lectra.asr.base import TranscriptResult, TranscriptSegment
from lectra.db.repository import Repository
from lectra.ingestion.models import IngestionError, ResolvedMedia
from lectra.llm.providers import LLMProviderError, MockLLMProvider
from lectra.llm.router import LLMRouter
from lectra.worker.pipeline import LecturePipeline, PipelineJobInput


class _FakeResolver:
    def __init__(self, tmp_dir: Path, delay_sec: float = 0.05, fail: IngestionError | None = None):
        self.tmp_dir = tmp_dir
        self.delay_sec = delay_sec
        self.fail = fail
        self.calls = 0

    async def resolve_and_download(self, url: str, job_dir: Path, on_progress=None) -> ResolvedMedia:
        self.calls += 1
        await asyncio.sleep(self.delay_sec)
        if self.fail:
            raise self.fail
        raw = job_dir / "source.m4a"
        raw.write_bytes(b"\x00\x00\x00\x18ftypM4A ")
        return ResolvedMedia(
            local_path=raw,
            title="CS101 Lecture",
            duration_sec=120.0,
            source_domain="aparat.com",
            is_public_url=True,
        )


class _FakeNormalizer:
    def __init__(self):
        self.calls = 0

    async def normalize_to_wav(self, input_path: Path, wav_path: Path) -> float:
        self.calls += 1
        # Simulate ffmpeg conversion producing valid PCM16 header + bytes
        wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64)
        # Verify raw deletion will happen in pipeline right after normalize
        return 120.0


class _FakeASR:
    def __init__(self):
        self.calls = 0
        self.model_name = "en-fa.tzf"
        self.backend_name = "tinyasr-cli"

    async def transcribe(self, wav_path: Path, on_progress=None) -> TranscriptResult:
        self.calls += 1
        assert wav_path.exists()
        await asyncio.sleep(0.05)
        return TranscriptResult(
            detected_lang="fa",
            lang_confidence=0.95,
            duration_sec=120.0,
            speech_sec=100.0,
            text="این یک جلسه آموزشی درباره ساختار داده و گراف‌ها است.",
            segments=[
                TranscriptSegment(
                    id=0,
                    paragraph_id=0,
                    start_sec=0.0,
                    end_sec=10.0,
                    lang="fa",
                    text="این یک جلسه آموزشی درباره ساختار داده و گراف‌ها است.",
                    words=[],
                )
            ],
            word_count=10,
            processing_ms=50,
            asr_backend="tinyasr-cli",
            asr_model="en-fa.tzf",
        )


class _AlwaysFailProvider:
    name = "broken"
    model_id = "broken-1"

    async def generate_json(self, system_prompt, user_prompt, schema):
        raise LLMProviderError("all down")


@pytest.mark.asyncio
async def test_singleflight_runs_resolver_normalizer_asr_once_for_duplicate_urls(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "u1", "U1")
        await repo.upsert_user(2, "u2", "U2")
        resolver = _FakeResolver(tmp_path, delay_sec=0.1)
        normalizer = _FakeNormalizer()
        asr = _FakeASR()
        router = LLMRouter([MockLLMProvider()], max_retries=0, base_delay_sec=0.0)
        pipeline = LecturePipeline(
            repo=repo,
            resolver=resolver,
            normalizer=normalizer,
            asr=asr,
            llm_router=router,
            tmp_root=tmp_path / "jobs",
            max_concurrent_jobs=2,
        )

        j1 = await repo.create_job(1, 1, "url", "aparat.com", "urlhash123", "aparat.com/v/abc", True)
        j2 = await repo.create_job(2, 2, "url", "aparat.com", "urlhash123", "aparat.com/v/abc", True)

        r1, r2 = await asyncio.gather(
            pipeline.run_job(PipelineJobInput(job_id=j1, user_id=1, chat_id=1, source_type="url", url="https://aparat.com/v/abc", canonical_url_hash="urlhash123", is_public_url=True)),
            pipeline.run_job(PipelineJobInput(job_id=j2, user_id=2, chat_id=2, source_type="url", url="https://aparat.com/v/abc", canonical_url_hash="urlhash123", is_public_url=True)),
        )

        assert resolver.calls == 1
        assert normalizer.calls == 1
        assert asr.calls == 1
        assert r1.state == "COMPLETED"
        assert r2.state == "COMPLETED"
        assert r1.transcript_id == r2.transcript_id
        # Temp files must be cleaned up immediately
        jobs_dir = tmp_path / "jobs"
        assert not jobs_dir.exists() or list(jobs_dir.rglob("*")) == []
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_partial_llm_failure_keeps_transcript_deletes_wav_and_refunds_quota(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "u1", "U1", default_quota=3)
        ok, _ = await repo.try_reserve_quota(1)
        assert ok is True
        resolver = _FakeResolver(tmp_path, delay_sec=0.01)
        normalizer = _FakeNormalizer()
        asr = _FakeASR()
        router = LLMRouter([_AlwaysFailProvider()], max_retries=0, base_delay_sec=0.0)
        pipeline = LecturePipeline(
            repo=repo,
            resolver=resolver,
            normalizer=normalizer,
            asr=asr,
            llm_router=router,
            tmp_root=tmp_path / "jobs",
            max_concurrent_jobs=1,
        )
        j1 = await repo.create_job(1, 1, "url", "aparat.com", "urlhash_llm_fail", "aparat.com/v/xyz", True)
        res = await pipeline.run_job(
            PipelineJobInput(
                job_id=j1,
                user_id=1,
                chat_id=1,
                source_type="url",
                url="https://aparat.com/v/xyz",
                canonical_url_hash="urlhash_llm_fail",
                is_public_url=True,
            )
        )
        assert res.transcript_id is not None
        assert res.has_llm_artifacts is False
        assert res.state == "COMPLETED"
        assert res.error_code == "LLM_UNAVAILABLE"
        user = await repo.get_user(1)
        assert user["weekly_used"] == 0  # quota refunded on LLM failure!
        jobs_dir = tmp_path / "jobs"
        assert not jobs_dir.exists() or list(jobs_dir.rglob("*")) == []
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_lms_auth_error_fails_cleanly_and_refunds_quota(tmp_path: Path, caplog):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "u1", "U1", default_quota=3)
        await repo.try_reserve_quota(1)
        resolver = _FakeResolver(
            tmp_path,
            fail=IngestionError("LMS_AUTH_REQUIRED", "Login page at https://sima.uni.ac.ir/class?token=SECRET"),
        )
        pipeline = LecturePipeline(
            repo=repo,
            resolver=resolver,
            normalizer=_FakeNormalizer(),
            asr=_FakeASR(),
            llm_router=LLMRouter([MockLLMProvider()], max_retries=0, base_delay_sec=0.0),
            tmp_root=tmp_path / "jobs",
            max_concurrent_jobs=1,
        )
        j1 = await repo.create_job(1, 1, "url", "sima.uni.ac.ir", "uh_sima", "sima.uni.ac.ir/class", True)
        with caplog.at_level(logging.WARNING):
            res = await pipeline.run_job(
                PipelineJobInput(
                    job_id=j1,
                    user_id=1,
                    chat_id=1,
                    source_type="url",
                    url="https://sima.uni.ac.ir/class?token=SECRET",
                    canonical_url_hash="uh_sima",
                    is_public_url=True,
                )
            )
        assert res.state == "FAILED"
        assert res.error_code == "LMS_AUTH_REQUIRED"
        user = await repo.get_user(1)
        assert user["weekly_used"] == 0
        log_text = " ".join(r.getMessage() for r in caplog.records)
        assert f"Job {j1} FAILED" in log_text
        assert "domain=sima.uni.ac.ir" in log_text
        assert "code=LMS_AUTH_REQUIRED" in log_text
        assert "SECRET" not in log_text
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_singleflight_failure_without_secondary_waiter_leaves_no_unretrieved_future(tmp_path: Path):
    import gc

    loop = asyncio.get_running_loop()
    loop_errors: list[dict] = []
    prev_handler = loop.get_exception_handler()

    def _capture(l, ctx):
        loop_errors.append(ctx)

    loop.set_exception_handler(_capture)
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "u1", "U1", default_quota=3)
        resolver = _FakeResolver(
            tmp_path,
            fail=IngestionError("SSRF_BLOCKED", "Blocked target URL"),
        )
        pipeline = LecturePipeline(
            repo=repo,
            resolver=resolver,
            normalizer=_FakeNormalizer(),
            asr=_FakeASR(),
            llm_router=LLMRouter([MockLLMProvider()], max_retries=0, base_delay_sec=0.0),
            tmp_root=tmp_path / "jobs",
            max_concurrent_jobs=1,
        )
        j1 = await repo.create_job(1, 1, "url", "www.aparat.com", "uh_sf_fail", "aparat.com/v/fail", True)
        res = await pipeline.run_job(
            PipelineJobInput(
                job_id=j1,
                user_id=1,
                chat_id=1,
                source_type="url",
                url="https://www.aparat.com/v/fail",
                canonical_url_hash="uh_sf_fail",
                is_public_url=True,
            )
        )
        assert res.state == "FAILED"
        assert res.error_code == "SSRF_BLOCKED"
        gc.collect()
        await asyncio.sleep(0)
        unretrieved = [c for c in loop_errors if "never retrieved" in str(c.get("message", ""))]
        assert unretrieved == [], f"Unexpected unretrieved Future exceptions: {unretrieved}"
    finally:
        loop.set_exception_handler(prev_handler)
        await repo.close()
