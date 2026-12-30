"""Unit tests for concurrent LLM chunking, yt-dlp/FFmpeg flags, export cache, and telemetry."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from lectra.asr.base import TranscriptResult, TranscriptSegment
from lectra.bot.handlers.artifacts import _send_pdf
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.file_cache import ExportFileCache
from lectra.ingestion.ffmpeg_norm import FFmpegNormalizer
from lectra.ingestion.models import IngestionError, ResolvedMedia
from lectra.ingestion.ytdlp_resolver import YtDlpResolver
from lectra.llm.providers import LLMUsage, MockLLMProvider
from lectra.llm.router import LLMRouter
from lectra.llm.schemas import ChunkDigestOutput
from lectra.worker.pipeline import LecturePipeline, PipelineJobInput


def _long_transcript(n: int = 8) -> TranscriptResult:
    segs = [
        TranscriptSegment(
            id=i,
            paragraph_id=i,
            start_sec=float(i * 60),
            end_sec=float((i + 1) * 60),
            lang="en",
            text=f"MARKER_{i} " + ("word " * 120),
        )
        for i in range(n)
    ]
    return TranscriptResult(
        detected_lang="en",
        duration_sec=float(n * 60),
        text=" ".join(s.text for s in segs),
        segments=segs,
        word_count=n * 121,
        processing_ms=10,
        asr_backend="mock",
        asr_model="mock-v1",
    )


@pytest.mark.asyncio
async def test_llm_router_concurrent_chunks_bound_and_preserve_order():
    in_flight = 0
    peak_in_flight = 0

    class _SlowOrderedProvider:
        name = "slow"
        model_id = "slow-1"

        async def generate_json(self, system_prompt: str, user_prompt: str, schema):
            nonlocal in_flight, peak_in_flight
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            # Extract chunk number from "Chunk k/N" to finish later chunks faster
            marker = "0"
            if "Chunk " in user_prompt:
                num = user_prompt.split("Chunk ", 1)[1].split("/", 1)[0]
                marker = num
                await asyncio.sleep(max(0.005, 0.04 - int(num) * 0.005))
            in_flight -= 1
            return (
                ChunkDigestOutput(summary_fa=f"CHUNK_{marker}", key_points=[f"kp_{marker}"]),
                LLMUsage(input_tokens=5, output_tokens=5, latency_ms=10),
            )

    router = LLMRouter(
        [_SlowOrderedProvider()],
        chunk_target_tokens=200,
        chunk_overlap_tokens=0,
        max_concurrency=3,
    )
    ctx, metas = await router._prepare_context_text(_long_transcript(6))
    assert peak_in_flight <= 3
    assert len(metas) >= 4
    positions = [ctx.index(f"CHUNK_{i}") for i in range(1, len(metas) + 1)]
    assert positions == sorted(positions)


@pytest.mark.asyncio
async def test_llm_router_respects_is_cancelled_before_dispatch():
    provider = MagicMock()
    provider.name = "mock"
    provider.model_id = "mock-1"
    provider.generate_json = AsyncMock()
    router = LLMRouter([provider], chunk_target_tokens=200, max_concurrency=2)

    with pytest.raises(asyncio.CancelledError):
        await router._prepare_context_text(_long_transcript(4), is_cancelled=lambda: True)
    provider.generate_json.assert_not_awaited()


def test_ytdlp_concurrent_fragments_and_ffmpeg_threads():
    resolver = YtDlpResolver(concurrent_fragments=6)
    args = resolver._base_args("http://127.0.0.1:9999")
    idx = args.index("--concurrent-fragments")
    assert args[idx + 1] == "6"

    captured_hls_cmd: list[str] = []

    async def _fake_run(cmd, timeout_sec):
        captured_hls_cmd.extend(cmd)
        return 1, b"", b"boom"

    resolver._run = _fake_run  # type: ignore[method-assign]
    with pytest.raises(IngestionError):
        asyncio.run(resolver._download_hls_with_ytdlp("https://cdn.example.com/a.m3u8", "http://127.0.0.1:9", Path(".")))
    assert "-f" in captured_hls_cmd
    assert captured_hls_cmd[captured_hls_cmd.index("-f") + 1] == "bestaudio/best"


@pytest.mark.asyncio
async def test_ffmpeg_normalizer_uses_vn_mono_16k_and_all_threads(tmp_path: Path, monkeypatch):
    wav = tmp_path / "out.wav"
    captured: list[str] = []

    class _FakeProc:
        returncode = 0
        pid = 123

        async def communicate(self):
            wav.write_bytes(b"RIFF" + b"\x00" * 100)
            return b"", b""

        async def wait(self):
            return 0

    async def _fake_exec(*cmd, **kwargs):
        captured.extend(cmd)
        return _FakeProc()

    norm = FFmpegNormalizer()
    norm.probe = AsyncMock(return_value=10.0)  # type: ignore[method-assign]
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    await norm.normalize_to_wav(tmp_path / "in.mp4", wav)
    for flag in ("-vn", "-ac", "1", "-ar", "16000", "-threads", "0"):
        assert flag in captured


@pytest.mark.asyncio
async def test_export_file_cache_isolation_and_pdf_lazy_reuse(tmp_path: Path, monkeypatch):
    cache = ExportFileCache(tmp_path / "cache")
    cache.put(10, 1, "kp", "pdf", b"%PDF-ALICE")
    assert cache.get(10, 1, "kp", "pdf") == b"%PDF-ALICE"
    assert cache.get(20, 1, "kp", "pdf") is None
    with pytest.raises(ValueError):
        cache.path_for(10, 1, "../evil", "pdf")

    # Verify _send_pdf hits cache on second call without invoking Typst again
    render_spy = AsyncMock(return_value=b"%PDF-RENDERED")
    monkeypatch.setattr("lectra.bot.handlers.artifacts.render_pdf_with_typst", render_spy)
    cb = MagicMock()
    cb.from_user = MagicMock(id=55)
    cb.message = MagicMock()
    cb.message.answer_document = AsyncMock()
    cfg = Settings(export_cache_dir=tmp_path / "cache")

    await _send_pdf(cb, 77, "kp", {"title": "t"}, "lectra_77.pdf", cfg)
    assert render_spy.await_count == 1
    await _send_pdf(cb, 77, "kp", {"title": "t"}, "lectra_77.pdf", cfg)
    assert render_spy.await_count == 1


@pytest.mark.asyncio
async def test_pipeline_logs_stage_timings_on_completion(tmp_path: Path, caplog):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "s", "S")
        jid = await repo.create_job(1, 1, "url", "aparat.com", "h1", "aparat.com/v/1", True)
        raw_file = tmp_path / "src.mp3"
        raw_file.write_bytes(b"ID3" + b"\x00" * 50)

        resolver = SimpleNamespace(
            resolve_and_download=AsyncMock(
                return_value=ResolvedMedia(
                    local_path=raw_file,
                    title="Lecture",
                    duration_sec=10.0,
                    source_domain="aparat.com",
                    is_public_url=True,
                )
            )
        )

        async def _fake_norm(src: Path, dst: Path) -> float:
            dst.write_bytes(b"RIFF" + b"\x00" * 64)
            return 10.0

        normalizer = SimpleNamespace(normalize_to_wav=_fake_norm)
        asr = SimpleNamespace(
            backend_name="mock-asr",
            model_name="mock-model",
            transcribe=AsyncMock(
                return_value=TranscriptResult(
                    detected_lang="fa",
                    duration_sec=10.0,
                    text="سلام",
                    segments=[],
                    word_count=1,
                    processing_ms=5,
                    asr_backend="mock-asr",
                    asr_model="mock-model",
                )
            ),
        )
        pipeline = LecturePipeline(
            repo=repo,
            resolver=resolver,
            normalizer=normalizer,
            asr=asr,
            llm_router=LLMRouter([MockLLMProvider()], max_retries=0),
            tmp_root=tmp_path / "tmp",
        )
        with caplog.at_level("INFO"):
            res = await pipeline.run_job(
                PipelineJobInput(
                    job_id=jid,
                    user_id=1,
                    chat_id=1,
                    source_type="url",
                    url="https://www.aparat.com/v/1",
                    canonical_url_hash="h1",
                )
            )
        assert res.state == "COMPLETED"
        timing_logs = [r.getMessage() for r in caplog.records if "timings:" in r.getMessage()]
        assert timing_logs
        for field in ("download_s=", "ffmpeg_s=", "asr_s=", "llm_s=", "total_s="):
            assert field in timing_logs[0]
    finally:
        await repo.close()
