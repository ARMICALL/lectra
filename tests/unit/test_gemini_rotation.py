"""Unit tests for multi-key Gemini rotation, model fallback, and subtitle-first VTT extraction."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from lectra.asr.base import TranscriptResult, TranscriptSegment
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.ingestion.models import ResolvedMedia
from lectra.ingestion.ytdlp_resolver import (
    parse_vtt_to_transcript,
    pick_preferred_subtitle_lang,
)
from lectra.llm.providers import GeminiProvider, LLMUsage, MockLLMProvider
from lectra.llm.router import LLMRouter, build_providers_from_settings
from lectra.worker.pipeline import LecturePipeline, PipelineJobInput


class _TinySchema(BaseModel):
    answer: str


def _fake_client(handler):
    client = MagicMock()
    client.aio.interactions.create = AsyncMock(side_effect=handler)
    return client


def _ok_resp(text: str = '{"answer":"ok"}'):
    return SimpleNamespace(
        output_text=text,
        usage=SimpleNamespace(total_input_tokens=5, total_output_tokens=7),
    )


def test_settings_gemini_key_list_and_backward_compat():
    multi = Settings(
        _env_file=None,
        gemini_api_keys=" key_alpha , key_beta , , key_alpha , key_gamma ",
        gemini_api_key="legacy_single",
    )
    assert multi.gemini_api_key_list == ["key_alpha", "key_beta", "key_gamma", "legacy_single"]
    assert multi.gemini_model == "gemini-2.5-flash"
    assert multi.gemini_fallback_model == "gemini-2.5-flash-lite"
    assert multi.llm_provider_order_list == ["groq", "gemini", "freemodel", "avalai"]

    blank_order = Settings(_env_file=None, llm_provider_order="   ")
    assert blank_order.llm_provider_order_list == ["groq", "gemini", "freemodel", "avalai"]

    legacy = Settings(_env_file=None, gemini_api_keys="", gemini_api_key=" legacy_single ")
    assert legacy.gemini_api_key_list == ["legacy_single"]

    built = build_providers_from_settings(multi)
    gemini_list = [p for p in built if p.name == "gemini"]
    assert len(gemini_list) == 1
    assert isinstance(gemini_list[0], GeminiProvider)
    assert gemini_list[0]._keys == ("key_alpha", "key_beta", "key_gamma", "legacy_single")


@pytest.mark.asyncio
async def test_gemini_round_robin_rotation_and_per_key_429_cooldown(caplog):
    now = [100.0]
    provider = GeminiProvider(
        api_keys=["SECRET_KEY_ONE", "SECRET_KEY_TWO", "SECRET_KEY_THREE"],
        model_id="gemini-2.5-flash",
        fallback_model_id="gemini-2.5-flash-lite",
        key_cooldown_sec=60.0,
        clock=lambda: now[0],
    )
    calls: list[tuple[int, str]] = []

    def _make_handler(idx: int):
        async def _create(**kwargs):
            model = kwargs["model"]
            calls.append((idx, model))
            if idx == 0 and model == "gemini-2.5-flash":
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return _ok_resp(f'{{"answer":"from_{idx}"}}')

        return _create

    provider._clients = {i: _fake_client(_make_handler(i)) for i in range(3)}

    with caplog.at_level("WARNING"):
        # Request 1: key#1 hits 429 -> rotates immediately to key#2!
        r1, u1 = await provider.generate_json("sys", "usr", _TinySchema)
        assert r1.answer == "from_1"
        assert u1.model_id == "gemini-2.5-flash"

        # Request 2: cursor starts at key#3 (healthy)
        r2, _ = await provider.generate_json("sys", "usr", _TinySchema)
        assert r2.answer == "from_2"

        # Request 3: skips cooling key#1 and rotates to key#2
        r3, _ = await provider.generate_json("sys", "usr", _TinySchema)
        assert r3.answer == "from_1"

    assert calls == [
        (0, "gemini-2.5-flash"),
        (1, "gemini-2.5-flash"),
        (2, "gemini-2.5-flash"),
        (1, "gemini-2.5-flash"),
    ]
    assert "gemini[key#1]" in caplog.text
    for secret in ("SECRET_KEY_ONE", "SECRET_KEY_TWO", "SECRET_KEY_THREE"):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_gemini_fallback_model_then_router_failover():
    now = [0.0]
    provider = GeminiProvider(
        api_keys=["k1", "k2"],
        model_id="gemini-2.5-flash",
        fallback_model_id="gemini-2.5-flash-lite",
        key_cooldown_sec=60.0,
        clock=lambda: now[0],
    )
    lite_hits = []

    def _make_handler(idx: int):
        async def _create(**kwargs):
            if kwargs["model"] == "gemini-2.5-flash":
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            lite_hits.append((idx, kwargs["model"]))
            return _ok_resp('{"answer":"lite_ok"}')

        return _create

    class _BackupProvider:
        name = "backup"
        model_id = "backup-1"

        async def generate_json(self, system_prompt, user_prompt, schema):
            return schema.model_validate({"answer": "backup_ok"}), LLMUsage(1, 1, 1)

    provider._clients = {0: _fake_client(_make_handler(0)), 1: _fake_client(_make_handler(1))}
    router = LLMRouter([provider, _BackupProvider()], cooldown_sec=60.0, clock=lambda: now[0])

    # Falls back to gemini-2.5-flash-lite and records actual model_id in CallMeta!
    out, meta = await router.generate_json("sys", "usr", _TinySchema)
    assert out.answer == "lite_ok"
    assert meta.provider == "gemini"
    assert meta.model_id == "gemini-2.5-flash-lite"
    assert lite_hits == [(0, "gemini-2.5-flash-lite")]

    # Now exhaust fallback model too -> fails over cleanly to backup provider!
    def _all_429(**kwargs):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    provider._clients = {0: _fake_client(_all_429), 1: _fake_client(_all_429)}
    out2, meta2 = await router.generate_json("sys", "usr", _TinySchema)
    assert out2.answer == "backup_ok"
    assert meta2.provider == "backup"


@pytest.mark.asyncio
async def test_gemini_single_key_backward_compat_and_usage_model_id():
    provider = GeminiProvider(api_key="single_key", model_id="gemini-2.5-flash")
    provider._clients = {0: _fake_client(lambda **kwargs: _ok_resp('{"answer":"single"}'))}
    res, usage = await provider.generate_json("sys", "usr", _TinySchema)
    assert res.answer == "single"
    assert isinstance(usage, LLMUsage)
    assert usage.model_id == "gemini-2.5-flash"


def test_subtitle_first_pick_and_vtt_parser():
    assert pick_preferred_subtitle_lang({"subtitles": {"de": [{}], "fa-IR": [{}]}}) == "fa-IR"
    assert (
        pick_preferred_subtitle_lang({"automatic_captions": {"en-US": [{}], "es": [{}]}}) == "en-US"
    )
    assert pick_preferred_subtitle_lang({"subtitles": {"fr": [{}]}}) is None

    vtt = (
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:04.500\n"
        "<c>سلام به همه</c> دانشجویان عزیز\n\n"
        "00:00:04.500 --> 00:00:08.000\n"
        "سلام به همه دانشجویان عزیز\n"
        "امروز درباره <b>الگوریتم</b> صحبت می‌کنیم\n"
    )
    tr = parse_vtt_to_transcript(vtt, "fa-IR", duration_hint=12.0)
    assert tr is not None
    assert tr.detected_lang == "fa"
    assert tr.asr_backend == "ytdlp-subs"
    assert tr.duration_sec == 12.0
    assert tr.text.count("سلام به همه دانشجویان عزیز") == 1
    assert "<b>" not in tr.text
    assert "<c>" not in tr.text
    assert parse_vtt_to_transcript("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nok\n", "en") is None


@pytest.mark.asyncio
async def test_pipeline_subtitle_first_skips_ffmpeg_and_asr(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "s", "Student")
        jid = await repo.create_job(1, 1, "url", "example.edu", "h_sub", "example.edu/lec1")

        sub_tr = TranscriptResult(
            text="Binary search halves the sorted array at every step.",
            segments=[
                TranscriptSegment(
                    id=0,
                    paragraph_id=0,
                    start_sec=0.0,
                    end_sec=10.0,
                    lang="en",
                    text="Binary search halves the sorted array at every step.",
                    words=[],
                )
            ],
            detected_lang="en",
            lang_confidence=0.95,
            duration_sec=10.0,
            word_count=9,
            asr_backend="ytdlp-subs",
            asr_model="subtitle:en",
            processing_ms=0,
        )
        resolver = SimpleNamespace(
            resolve_and_download=AsyncMock(
                return_value=ResolvedMedia(
                    local_path=None,
                    title="Subtitled Class",
                    duration_sec=10.0,
                    source_domain="example.edu",
                    is_public_url=True,
                    pre_extracted_transcript=sub_tr,
                )
            )
        )
        normalizer = SimpleNamespace(normalize_to_wav=AsyncMock())
        asr = SimpleNamespace(model_name="whisper", transcribe=AsyncMock())

        pipeline = LecturePipeline(
            repo=repo,
            resolver=resolver,
            normalizer=normalizer,
            asr=asr,
            llm_router=LLMRouter([MockLLMProvider()]),
            tmp_root=tmp_path / "tmp",
        )
        item = PipelineJobInput(
            job_id=jid,
            user_id=1,
            chat_id=1,
            source_type="url",
            url="https://example.edu/lec1",
            canonical_url_hash="h_sub",
            is_public_url=True,
        )
        res = await pipeline.run_job(item)
        assert res.state == "COMPLETED"
        assert res.has_llm_artifacts is True
        normalizer.normalize_to_wav.assert_not_awaited()
        asr.transcribe.assert_not_awaited()
        saved = await repo.get_transcript(res.transcript_id)
        assert saved["asr_backend"] == "ytdlp-subs"
    finally:
        await repo.close()


def test_config_splits_and_strips_quotes_from_gemini_api_key_singular_and_freemodel_limits():
    settings = Settings(
        _env_file=None,
        llm_provider_order="groq,gemini,freemodel,openrouter,avalai",
        gemini_api_keys="",
        gemini_api_key='"AQ.key1", \'AQ.key2\', AQ.key3 , "AQ.key4"',
        freemodel_in_api_key="fm-test",
        groq_api_key="gq-test",
        openrouter_api_key="or-test",
        avalai_api_key="av-test",
    )
    assert settings.gemini_api_key_list == ["AQ.key1", "AQ.key2", "AQ.key3", "AQ.key4"]
    built = {p.name: p for p in build_providers_from_settings(settings)}
    assert built["freemodel"].timeout_sec == 35.0
    assert built["gemini"].timeout_sec == 30.0
    assert built["groq"].timeout_sec == 25.0
    assert built["openrouter"].timeout_sec == 35.0
    assert built["avalai"].timeout_sec == 85.0
    assert len(built["gemini"]._keys) == 4
    r = LLMRouter(list(built.values()))
    assert r.max_retries == 1
    assert r.base_delay_sec == 0.5


@pytest.mark.asyncio
async def test_gemini_401_rotates_all_4_keys_before_cooldown_and_warns_bad_format(caplog):
    from lectra.llm.providers import LLMProviderError

    provider = GeminiProvider(
        api_keys=["AQ.secret_one", "AQ.secret_two", "AQ.secret_three", "BAD_FORMAT_KEY"],
        model_id="gemini-2.5-flash",
        fallback_model_id="gemini-2.5-flash-lite",
        key_cooldown_sec=60.0,
        auth_cooldown_sec=600.0,
    )
    attempted: list[int] = []

    def _make_handler(idx: int):
        async def _create(**kwargs):
            attempted.append(idx)
            if idx < 3:
                raise RuntimeError("401 Unauthorized")
            return _ok_resp('{"answer":"from_4th"}')

        return _create

    provider._clients = {i: _fake_client(_make_handler(i)) for i in range(4)}
    router = LLMRouter([provider])

    with caplog.at_level("WARNING"):
        out, meta = await router.generate_json("sys", "usr", _TinySchema)

    assert out.answer == "from_4th"
    assert meta.provider == "gemini"
    assert attempted == [0, 1, 2, 3]
    # Gemini succeeded on key#4 -> MUST NOT be on router cooldown!
    assert not router._is_on_cooldown("gemini")
    assert "unexpected key format" in caplog.text
    for secret in ("AQ.secret_one", "AQ.secret_two", "AQ.secret_three", "BAD_FORMAT_KEY"):
        assert secret not in caplog.text

    # When ALL keys fail with 401 -> bubbles LLMProviderError(401) and cools gemini.
    async def _always_401(**kwargs):
        raise RuntimeError("401 Unauthorized")

    p_dead = GeminiProvider(api_keys=["AQ.k1", "AQ.k2"], fallback_model_id="")
    p_dead._clients = {0: _fake_client(_always_401), 1: _fake_client(_always_401)}
    r_dead = LLMRouter([p_dead])
    with pytest.raises(Exception, match="401"):
        await r_dead.generate_json("sys", "usr", _TinySchema)
    assert r_dead._is_on_cooldown("gemini")
    assert isinstance(LLMProviderError("x", 401), RuntimeError)


@pytest.mark.asyncio
async def test_waterfall_rechunks_on_every_hop_into_groq_and_splits_once_on_413(caplog):
    from lectra.llm.providers import LLMProviderError

    # Long Persian lecture (~6500 estimated Persian tokens)
    segs = [
        TranscriptSegment(
            id=i,
            paragraph_id=i,
            start_sec=float(i * 10),
            end_sec=float((i + 1) * 10),
            lang="fa",
            text=("این یک توضیح تحلیلی درباره مفاهیم الگوریتم و ساختار داده در کلاس دانشگاهی است. " * 2),
            words=[],
        )
        for i in range(60)
    ]
    tr = TranscriptResult(
        text=" ".join(s.text for s in segs),
        segments=segs,
        detected_lang="fa",
        lang_confidence=0.98,
        duration_sec=600.0,
        word_count=900,
        asr_backend="groq",
        asr_model="whisper-large-v3-turbo",
        processing_ms=10,
    )

    class _TimeoutFM:
        name = "freemodel"
        model_id = "fm-1"

        async def generate_json(self, system_prompt, user_prompt, schema):
            raise LLMProviderError("freemodel HTTP error: ReadTimeout")

    class _AuthFailGemini:
        name = "gemini"
        model_id = "gemini-2.5-flash"

        async def generate_json(self, system_prompt, user_prompt, schema):
            raise LLMProviderError("gemini[key#1] request failed (HTTP 401)", status_code=401)

    groq_lens: list[int] = []
    groq_413_fired = [False]

    class _GroqSplitOnce:
        name = "groq"
        model_id = "openai/gpt-oss-120b"

        async def generate_json(self, system_prompt, user_prompt, schema):
            groq_lens.append(len(user_prompt))
            if not groq_413_fired[0]:
                groq_413_fired[0] = True
                raise LLMProviderError("groq returned HTTP 413", status_code=413)
            return await MockLLMProvider().generate_json(system_prompt, user_prompt, schema)

    router = LLMRouter(
        [_TimeoutFM(), _AuthFailGemini(), _GroqSplitOnce(), MockLLMProvider()],
        chunk_target_tokens=16000,
        freemodel_chunk_target_tokens=5500,
        fallback_chunk_target_tokens=2000,
        groq_pacing_sec=0.0,
    )
    assert router._effective_chunk_target(_TimeoutFM()) == 5500
    assert router._effective_chunk_target(_GroqSplitOnce()) == 2000

    with caplog.at_level("WARNING"):
        out, meta = await router.generate_key_points(tr)

    assert out.title_fa
    assert meta.provider == "groq"
    # Misleading "no fallback remaining" MUST NOT appear for freemodel or gemini!
    assert "no fallback remaining" not in caplog.text
    assert "re-chunking to 2000 tokens, concurrency=1" in caplog.text
    # First Groq call hit 413 -> split roughly in half once!
    assert len(groq_lens) >= 2
    assert groq_lens[1] < groq_lens[0]

