"""Unit tests for Persian token estimation, blank-item schema stripping, 413 trim, cooldown, and pacing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from lectra.asr.base import TranscriptResult, TranscriptSegment
from lectra.llm.chunker import chunk_segments, estimate_tokens
from lectra.llm.context import build_study_source_transcript
from lectra.llm.providers import LLMProviderError, LLMRateLimitError, LLMUsage
from lectra.llm.router import LLMRouter
from lectra.llm.schemas import (
    AnkiDeckOutput,
    ChunkDigestOutput,
    KeyPointsOutput,
    QuizOutput,
)


def _make_long_persian_transcript(count: int = 12) -> TranscriptResult:
    segs = [
        TranscriptSegment(
            id=i,
            paragraph_id=i,
            start_sec=float(i * 60),
            end_sec=float((i + 1) * 60),
            lang="fa",
            text=f"بخش {i}: توضیح مفصل درباره الگوریتم‌های بهینه‌سازی و یادگیری ماشین در شبکه‌های عصبی. " * 12,
        )
        for i in range(count)
    ]
    return TranscriptResult(
        detected_lang="fa",
        duration_sec=float(count * 60),
        text="\n".join(s.text for s in segs),
        segments=segs,
        word_count=count * 120,
        processing_ms=10,
        asr_backend="mock",
        asr_model="mock-v1",
    )


def test_persian_token_estimation_and_groq_chunk_budget():
    en_text = "gradient descent optimization step " * 20
    fa_text = "الگوریتم کاهش گرادیان در یادگیری عمیق " * 20
    en_tok = estimate_tokens(en_text)
    fa_tok = estimate_tokens(fa_text)
    # Non-ASCII Persian must estimate substantially higher than equal-length English
    assert fa_tok > en_tok * 1.3
    assert en_tok <= len(en_text) // 3

    tr = _make_long_persian_transcript(10)
    chunks = chunk_segments(tr.segments, target_tokens=2000, overlap_tokens=150)
    assert len(chunks) >= 2
    assert all(ch.estimated_tokens <= 2200 for ch in chunks)


def test_schema_strips_empty_strings_whitespace_and_null_items():
    digest = ChunkDigestOutput.model_validate(
        {
            "summary_fa": "خلاصه آزمایشی",
            "key_points": ["نکته اول"],
            "exam_hints": [],
            "technical_terms": [
                "",
                "   ",
                None,
                {"term": "SGD", "fa": "کاهش گرادیان تصادفی"},
                json.dumps({"term": "Epoch", "fa": "دوره"}),
                "",
            ],
        }
    )
    assert len(digest.technical_terms) == 2
    assert digest.technical_terms[0].term == "SGD"
    assert digest.technical_terms[1].term == "Epoch"

    kp = KeyPointsOutput.model_validate(
        {
            "title_fa": "عنوان",
            "executive_summary_fa": "خلاصه",
            "sections": ["", None, {"heading": "مقدمه", "bullets": ["الف"]}],
            "technical_terms": ["  ", None],
        }
    )
    assert len(kp.sections) == 1
    assert kp.technical_terms == []

    quiz = QuizOutput.model_validate(
        {
            "title_fa": "آزمون",
            "questions": [
                "",
                None,
                {
                    "question": "سوال؟",
                    "options": ["۱", "۲", "۳", "۴"],
                    "correct_option_id": 1,
                    "explanation": "توضیح",
                },
            ],
        }
    )
    assert len(quiz.questions) == 1

    anki = AnkiDeckOutput.model_validate(
        {
            "title_fa": "کارت‌ها",
            "cards": ["", " ", None, {"front": "پرسش", "back": "پاسخ", "tags": ["t1"]}],
        }
    )
    assert len(anki.cards) == 1


@pytest.mark.asyncio
async def test_router_413_recovery_trims_and_succeeds():
    seen_lengths: list[int] = []

    class _StrictSizeProvider:
        name = "groq"
        model_id = "openai/gpt-oss-120b"

        async def generate_json(self, system_prompt: str, user_prompt: str, schema):
            seen_lengths.append(len(user_prompt))
            if len(seen_lengths) == 1:
                raise LLMProviderError("groq returned HTTP 413", status_code=413)
            return (
                ChunkDigestOutput(summary_fa="OK", key_points=[]),
                LLMUsage(input_tokens=10, output_tokens=5, latency_ms=5),
            )

    router = LLMRouter([_StrictSizeProvider()], max_retries=0, groq_pacing_sec=0.0)
    long_text = ("کلمه " * 500).strip()
    out, _meta = await router._call_with_413_recovery(
        lambda txt, lang, sc: ("sys", f"BODY:\n{txt}"),
        long_text,
        "fa",
        ChunkDigestOutput,
    )
    assert out.summary_fa == "OK"
    assert len(seen_lengths) == 2
    assert seen_lengths[1] < seen_lengths[0] * 0.7


@pytest.mark.asyncio
async def test_router_groq_sequential_pacing_and_gemini_cooldown():
    now = [0.0]
    gemini_calls = 0
    in_flight = 0
    peak_groq = 0
    sleep_spy = AsyncMock()

    class _RateLimitedGemini:
        name = "gemini"
        model_id = "gemini-helium"

        async def generate_json(self, system_prompt: str, user_prompt: str, schema):
            nonlocal gemini_calls
            gemini_calls += 1
            raise LLMRateLimitError("Gemini 429", retry_after_sec=60.0)

    class _HealthyGroq:
        name = "groq"
        model_id = "openai/gpt-oss-120b"

        async def generate_json(self, system_prompt: str, user_prompt: str, schema):
            nonlocal in_flight, peak_groq
            in_flight += 1
            peak_groq = max(peak_groq, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1
            return (
                ChunkDigestOutput(summary_fa="OK", key_points=[]),
                LLMUsage(input_tokens=10, output_tokens=5, latency_ms=5),
            )

    router = LLMRouter(
        [_RateLimitedGemini(), _HealthyGroq()],
        max_retries=0,
        max_concurrency=3,
        cooldown_sec=60.0,
        groq_pacing_sec=0.6,
        clock=lambda: now[0],
    )
    tr = _make_long_persian_transcript(6)
    import unittest.mock as um

    with um.patch("lectra.llm.router.asyncio.sleep", sleep_spy):
        ctx, _metas = await router._prepare_context_text(tr, target_tokens=1800)
        assert "OK" in ctx
        assert peak_groq == 1
        assert sleep_spy.await_count >= 1
        # Second call during 60s cooldown must skip Gemini completely!
        prev_gemini = gemini_calls
        await router._prepare_context_text(tr, target_tokens=1800)
        assert gemini_calls == prev_gemini


def test_flashcards_study_context_prefers_summary_and_stays_under_budget(tmp_path: Path):
    tr = _make_long_persian_transcript(20)
    t_row = {
        "plain_text": tr.text,
        "segments_json": json.dumps([s.model_dump() for s in tr.segments], ensure_ascii=False),
        "detected_lang": "fa",
        "lang_confidence": 0.99,
        "duration_sec": tr.duration_sec,
        "word_count": tr.word_count,
        "asr_backend": "groq-whisper",
        "asr_model": "whisper-large-v3-turbo",
        "processing_ms": 100,
    }
    kp = {
        "title_fa": "الگوریتم‌های بهینه‌سازی",
        "executive_summary_fa": "بررسی روش کاهش گرادیان و نرخ یادگیری.",
        "sections": [
            {"timestamp": "00:00", "heading": "مقدمه", "bullets": ["نرخ یادگیری", "همگرایی"]}
        ],
        "technical_terms": [{"term": "LR", "fa": "نرخ یادگیری"}],
    }
    compact = build_study_source_transcript(t_row, key_points=kp, max_tokens=1800)
    assert estimate_tokens(compact.text) <= 1800
    assert "نرخ یادگیری" in compact.text
    assert "کاهش گرادیان" in compact.text
