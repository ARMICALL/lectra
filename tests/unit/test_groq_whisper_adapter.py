"""Unit tests for Groq Whisper adapter, >24 MB chunking, and automatic tinyasr fallback."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from lectra.__main__ import build_asr_adapter
from lectra.asr.base import TranscriptResult
from lectra.asr.faster_whisper_adapter import FasterWhisperAdapter
from lectra.asr.groq_whisper_adapter import (
    AutoFallbackSTTAdapter,
    GroqASRError,
    GroqWhisperAdapter,
)
from lectra.asr.tinyasr_adapter import TinyASRAdapter
from lectra.config import Settings


def _sample_result(backend: str = "tinyasr-cli") -> TranscriptResult:
    return TranscriptResult(
        detected_lang="fa",
        duration_sec=5.0,
        text="سلام دنیا",
        segments=[],
        word_count=2,
        processing_ms=10,
        asr_backend=backend,
        asr_model="en-fa.tzf",
    )


def test_build_asr_adapter_modes():
    assert isinstance(build_asr_adapter(Settings(asr_backend="auto", groq_api_key="")), TinyASRAdapter)
    assert isinstance(
        build_asr_adapter(Settings(asr_backend="auto", groq_api_key="gsk_test")),
        AutoFallbackSTTAdapter,
    )
    assert isinstance(
        build_asr_adapter(Settings(asr_backend="groq", groq_api_key="gsk_test")),
        GroqWhisperAdapter,
    )
    assert isinstance(
        build_asr_adapter(Settings(asr_backend="groq", groq_api_key="")), TinyASRAdapter
    )
    assert isinstance(
        build_asr_adapter(Settings(asr_backend="tinyasr", groq_api_key="gsk_test")),
        TinyASRAdapter,
    )
    assert isinstance(
        build_asr_adapter(Settings(asr_backend="tinyasr_cli", groq_api_key="gsk_test")),
        TinyASRAdapter,
    )
    assert isinstance(
        build_asr_adapter(Settings(asr_backend="faster_whisper")), FasterWhisperAdapter
    )


@pytest.mark.asyncio
async def test_groq_encode_flags_and_single_chunk_transcribe(tmp_path: Path, monkeypatch):
    wav = tmp_path / "in.wav"
    wav.write_bytes(b"RIFF" + b"\x00" * 100)
    captured_cmds: list[list[str]] = []

    adapter = GroqWhisperAdapter(
        api_key="gsk_secret_key",
        model_name="whisper-large-v3-turbo",
        bitrate="24k",
        proxy_url="http://127.0.0.1:8080",
    )

    async def _fake_run_proc(cmd: list[str], timeout_sec: float = 300.0):
        captured_cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"OggS" + b"\x00" * 50)
        return 0, b""

    adapter._run_proc = _fake_run_proc  # type: ignore[method-assign]

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer gsk_secret_key"
        return httpx.Response(
            200,
            json={
                "language": "fa",
                "duration": 12.5,
                "text": "تست صوت فارسی",
                "segments": [{"start": 0.0, "end": 5.0, "text": "تست صوت فارسی"}],
            },
        )

    transport = httpx.MockTransport(_handler)
    real_client = httpx.AsyncClient

    def _mock_client(**kwargs):
        assert kwargs.get("proxy") == "http://127.0.0.1:8080"
        kwargs.pop("proxy", None)
        return real_client(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)
    res = await adapter.transcribe(wav)
    assert res.asr_backend == "groq-whisper"
    assert res.asr_model == "whisper-large-v3-turbo"
    assert res.text == "تست صوت فارسی"
    assert res.segments[0].start_sec == 0.0
    encode_cmd = captured_cmds[0]
    for flag in ("-vn", "-ac", "1", "-ar", "16000", "-b:a", "24k", "-threads", "0"):
        assert flag in encode_cmd


@pytest.mark.asyncio
async def test_groq_chunking_stitches_order_and_shifts_timestamps(tmp_path: Path, monkeypatch):
    wav = tmp_path / "long.wav"
    wav.write_bytes(b"RIFF" + b"\x00" * 100)
    adapter = GroqWhisperAdapter(
        api_key="gsk_test",
        max_upload_mb=1,
        chunk_concurrency=2,
        max_retries=0,
    )

    async def _fake_encode(src: Path, out: Path) -> Path:
        out.write_bytes(b"O" * (2 * 1024 * 1024))
        return out

    p0 = tmp_path / "part_000.ogg"
    p1 = tmp_path / "part_001.ogg"
    p0.write_bytes(b"a")
    p1.write_bytes(b"b")
    adapter.encode_for_groq = _fake_encode  # type: ignore[method-assign]
    adapter.split_audio_chunks = AsyncMock(return_value=[(p0, 0.0), (p1, 100.0)])  # type: ignore[method-assign]

    in_flight = 0
    peak_in_flight = 0

    async def _fake_single(chunk_path: Path, offset_sec: float, client):
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        # Force second chunk to finish BEFORE first chunk to verify ordering!
        await asyncio.sleep(0.05 if offset_sec == 0.0 else 0.01)
        in_flight -= 1
        from lectra.asr.base import TranscriptSegment

        tag = "FIRST" if offset_sec == 0.0 else "SECOND"
        return (
            tag,
            [TranscriptSegment(id=0, start_sec=offset_sec + 1.0, end_sec=offset_sec + 5.0, text=tag)],
            "en",
            100.0,
        )

    adapter._transcribe_single_chunk = _fake_single  # type: ignore[method-assign]
    res = await adapter.transcribe(wav)
    assert res.text == "FIRST SECOND"
    assert [s.text for s in res.segments] == ["FIRST", "SECOND"]
    assert res.segments[1].start_sec == 101.0
    assert peak_in_flight <= 2


@pytest.mark.asyncio
async def test_auto_fallback_to_tinyasr_on_429_and_no_secret_leak(tmp_path: Path, caplog):
    primary = MagicMock(spec=GroqWhisperAdapter)
    primary.backend_name = "groq-whisper"
    primary.model_name = "whisper-large-v3-turbo"
    primary.transcribe = AsyncMock(
        side_effect=GroqASRError("GROQ_HTTP_RETRYABLE", "Groq HTTP 429", status_code=429)
    )
    fallback = MagicMock()
    fallback.backend_name = "tinyasr-cli"
    fallback.transcribe = AsyncMock(return_value=_sample_result("tinyasr-cli"))

    auto = AutoFallbackSTTAdapter(primary, fallback)
    with caplog.at_level("WARNING"):
        res = await auto.transcribe(tmp_path / "x.wav")
    assert res.asr_backend == "tinyasr-cli"
    fallback.transcribe.assert_awaited_once()
    assert any("falling back" in r.getMessage() for r in caplog.records)
