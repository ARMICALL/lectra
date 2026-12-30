"""Provider-agnostic LLMRouter with 429 exponential backoff, failover, and Map-Reduce orchestration."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar
from urllib.parse import urlparse

from pydantic import BaseModel

from lectra.asr.base import TranscriptResult
from lectra.config import Settings
from lectra.llm.chunker import chunk_segments, estimate_tokens, format_hhmmss
from lectra.llm.prompts import (
    build_anki_prompt,
    build_cheat_sheet_prompt,
    build_chunk_digest_prompt,
    build_exam_points_prompt,
    build_key_points_prompt,
    build_lecture_qa_prompt,
    build_quiz_prompt,
    build_si_digest_prompt,
    build_translation_prompt,
)
from lectra.llm.providers import (
    GeminiProvider,
    LLMProvider,
    LLMProviderError,
    LLMRateLimitError,
    MockLLMProvider,
    OpenAICompatibleProvider,
)
from lectra.llm.schemas import (
    AnkiDeckOutput,
    CheatSheetOutput,
    ChunkDigestOutput,
    ExamPointsOutput,
    KeyPointsOutput,
    LectureAnswerOutput,
    QuizOutput,
    SIDigestOutput,
    TranslationChunkOutput,
    TranslationOutput,
)
from lectra.security.url_policy import should_use_outbound_proxy

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class LLMAllProvidersFailedError(RuntimeError):
    """Raised when every configured LLM provider failed after retries."""


@dataclass(frozen=True)
class CallMeta:
    provider: str
    model_id: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


def build_providers_from_settings(settings: Settings) -> list[LLMProvider]:
    domains = settings.outbound_proxy_domain_tuple
    proxy = settings.outbound_proxy_url

    def _proxy_for(url: str) -> str:
        host = (urlparse(url).hostname or "").lower()
        return proxy if proxy and should_use_outbound_proxy(host, domains) else ""

    providers: list[LLMProvider] = []
    for name in settings.llm_provider_order_list:
        if name == "gemini" and settings.gemini_api_key:
            providers.append(
                GeminiProvider(
                    api_key=settings.gemini_api_key,
                    model_id=settings.gemini_model,
                    timeout_sec=settings.llm_timeout_sec,
                    proxy_url=_proxy_for("https://generativelanguage.googleapis.com"),
                )
            )
        elif name == "groq" and settings.groq_api_key:
            base = "https://api.groq.com/openai/v1"
            providers.append(
                OpenAICompatibleProvider(
                    name="groq",
                    base_url=base,
                    api_key=settings.groq_api_key,
                    model_id=settings.groq_model,
                    timeout_sec=settings.llm_timeout_sec,
                    proxy_url=_proxy_for(base),
                )
            )
        elif name == "openrouter" and settings.openrouter_api_key:
            base = "https://openrouter.ai/api/v1"
            providers.append(
                OpenAICompatibleProvider(
                    name="openrouter",
                    base_url=base,
                    api_key=settings.openrouter_api_key,
                    model_id=settings.openrouter_model,
                    timeout_sec=settings.llm_timeout_sec,
                    proxy_url=_proxy_for(base),
                )
            )
        elif name == "ollama" and settings.ollama_base_url:
            base = settings.ollama_base_url.rstrip("/") + "/v1"
            providers.append(
                OpenAICompatibleProvider(
                    name="ollama",
                    base_url=base,
                    api_key="",
                    model_id=settings.ollama_model,
                    timeout_sec=settings.llm_timeout_sec,
                    proxy_url="",  # Local Ollama stays direct
                )
            )
        elif name == "mock":
            providers.append(MockLLMProvider())
    return providers


_TIGHT_TPM_PROVIDERS = frozenset({"groq"})


class LLMRouter:
    def __init__(
        self,
        providers: list[LLMProvider],
        *,
        max_retries: int = 2,
        base_delay_sec: float = 1.0,
        chunk_target_tokens: int = 16000,
        fallback_chunk_target_tokens: int = 4500,
        chunk_overlap_tokens: int = 250,
        max_concurrency: int = 3,
    ) -> None:
        self.providers = list(providers)
        self.max_retries = max_retries
        self.base_delay_sec = base_delay_sec
        self.chunk_target_tokens = chunk_target_tokens
        self.fallback_chunk_target_tokens = fallback_chunk_target_tokens
        self.chunk_overlap_tokens = chunk_overlap_tokens
        self.max_concurrency = max(1, min(8, max_concurrency))
        logger.info(
            "LLMRouter initialized: order=%s models=%s chunk_target=%d fallback_chunk_target=%d max_concurrency=%d",
            [p.name for p in self.providers],
            [p.model_id for p in self.providers],
            self.chunk_target_tokens,
            self.fallback_chunk_target_tokens,
            self.max_concurrency,
        )

    def _effective_chunk_target(self, provider: LLMProvider) -> int:
        if provider.name in _TIGHT_TPM_PROVIDERS:
            return min(self.chunk_target_tokens, self.fallback_chunk_target_tokens)
        return self.chunk_target_tokens

    async def _call_single_provider(
        self,
        provider: LLMProvider,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        *,
        has_fallback: bool,
    ) -> tuple[T, CallMeta]:
        # When another fallback provider is ready, fail over immediately on 429/503 instead of stalling.
        attempts = 1 if has_fallback else (self.max_retries + 1)
        last_err: Exception | None = None
        for attempt in range(attempts):
            try:
                result, usage = await provider.generate_json(system_prompt, user_prompt, schema)
                return result, CallMeta(
                    provider=provider.name,
                    model_id=provider.model_id,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    latency_ms=usage.latency_ms,
                )
            except LLMRateLimitError as exc:
                last_err = exc
                if not has_fallback and attempt < self.max_retries:
                    wait = exc.retry_after_sec
                    if wait is None:
                        wait = self.base_delay_sec * (2**attempt) + random.uniform(
                            0.0, self.base_delay_sec * 0.25
                        )
                    if wait > 0:
                        await asyncio.sleep(min(wait, 30.0))
                    continue
                raise
            except LLMProviderError:
                raise
        assert last_err is not None
        raise last_err

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        *,
        providers: list[LLMProvider] | None = None,
    ) -> tuple[T, CallMeta]:
        chain = list(providers) if providers is not None else self.providers
        if not chain:
            raise LLMAllProvidersFailedError("No LLM providers configured")

        last_err: Exception | None = None
        for idx, provider in enumerate(chain):
            has_fallback = idx < len(chain) - 1
            try:
                return await self._call_single_provider(
                    provider, system_prompt, user_prompt, schema, has_fallback=has_fallback
                )
            except LLMProviderError as exc:
                last_err = exc
                status = getattr(exc, "status_code", None)
                if has_fallback:
                    next_p = chain[idx + 1]
                    logger.warning(
                        "LLM failover: %s (status=%s, reason=%s) -> %s",
                        provider.name,
                        status if status is not None else "unknown",
                        exc,
                        next_p.name,
                    )
                else:
                    logger.warning(
                        "LLM provider %s failed with no fallback remaining (status=%s, reason=%s)",
                        provider.name,
                        status if status is not None else "unknown",
                        exc,
                    )
        raise LLMAllProvidersFailedError(f"All LLM providers failed: {last_err}")

    async def _prepare_context_text(
        self,
        transcript: TranscriptResult,
        *,
        target_tokens: int | None = None,
        providers: list[LLMProvider] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[str, list[CallMeta]]:
        """Uses direct timestamped transcript when short, or concurrent Map-Reduce digest when long."""
        metas: list[CallMeta] = []
        full_formatted = (
            "\n\n".join(
                f"[{format_hhmmss(s.start_sec)}] {s.text.strip()}"
                for s in transcript.segments
                if s.text.strip()
            )
            or transcript.text
        )
        effective_target = target_tokens or self.chunk_target_tokens
        if estimate_tokens(full_formatted) <= effective_target:
            return full_formatted, metas

        chunks = chunk_segments(
            transcript.segments,
            target_tokens=effective_target,
            overlap_tokens=self.chunk_overlap_tokens,
        )
        if not chunks:
            return full_formatted, metas

        sem = asyncio.Semaphore(self.max_concurrency)

        async def _map_one(idx: int, ch) -> tuple[int, str, CallMeta]:
            if is_cancelled is not None and is_cancelled():
                raise asyncio.CancelledError()
            async with sem:
                if is_cancelled is not None and is_cancelled():
                    raise asyncio.CancelledError()
                sys_p, usr_p = build_chunk_digest_prompt(
                    ch.text, transcript.detected_lang, ch.index, len(chunks), ChunkDigestOutput
                )
                digest, meta = await self.generate_json(
                    sys_p, usr_p, ChunkDigestOutput, providers=providers
                )
                part = (
                    f"[{format_hhmmss(ch.start_sec)} - {format_hhmmss(ch.end_sec)}]\n"
                    + json.dumps(digest.model_dump(), ensure_ascii=False)
                )
                return idx, part, meta

        results = await asyncio.gather(*[_map_one(i, ch) for i, ch in enumerate(chunks)])
        results.sort(key=lambda r: r[0])
        digest_parts = [r[1] for r in results]
        metas = [r[2] for r in results]
        return "\n\n".join(digest_parts), metas

    async def _run_with_adaptive_failover(
        self,
        transcript: TranscriptResult,
        prompt_builder,
        schema: type[T],
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[T, CallMeta]:
        """Runs large-chunk prompt on primary; re-chunks cleanly if failing over to tight-TPM fallback."""
        if not self.providers:
            raise LLMAllProvidersFailedError("No LLM providers configured")
        if is_cancelled is not None and is_cancelled():
            raise asyncio.CancelledError()

        primary = self.providers[0]
        full_formatted = (
            "\n\n".join(
                f"[{format_hhmmss(s.start_sec)}] {s.text.strip()}"
                for s in transcript.segments
                if s.text.strip()
            )
            or transcript.text
        )
        est_tokens = estimate_tokens(full_formatted)
        has_fallback = len(self.providers) > 1
        primary_target = self._effective_chunk_target(primary)

        # Fast path: single-shot or large-chunk pass on primary provider.
        if not has_fallback or est_tokens <= self.fallback_chunk_target_tokens:
            ctx, metas = await self._prepare_context_text(
                transcript, target_tokens=primary_target, is_cancelled=is_cancelled
            )
            sys_p, usr_p = prompt_builder(ctx, transcript.detected_lang, schema)
            out, meta = await self.generate_json(sys_p, usr_p, schema)
            return out, _combine_meta([*metas, meta])

        # Try primary provider with its large chunk budget first; fail over fast on 429/503.
        try:
            ctx, metas = await self._prepare_context_text(
                transcript,
                target_tokens=primary_target,
                providers=[primary],
                is_cancelled=is_cancelled,
            )
            sys_p, usr_p = prompt_builder(ctx, transcript.detected_lang, schema)
            out, meta = await self._call_single_provider(
                primary, sys_p, usr_p, schema, has_fallback=True
            )
            return out, _combine_meta([*metas, meta])
        except (LLMProviderError, LLMAllProvidersFailedError) as exc:
            fallback_chain = self.providers[1:]
            next_p = fallback_chain[0]
            status = getattr(exc, "status_code", None)
            logger.warning(
                "LLM failover: %s (status=%s, reason=%s) -> %s (re-chunking to %d tokens)",
                primary.name,
                status if status is not None else "unknown",
                exc,
                next_p.name,
                self._effective_chunk_target(next_p),
            )
            fb_target = self._effective_chunk_target(next_p)
            ctx, metas = await self._prepare_context_text(
                transcript,
                target_tokens=fb_target,
                providers=fallback_chain,
                is_cancelled=is_cancelled,
            )
            sys_p, usr_p = prompt_builder(ctx, transcript.detected_lang, schema)
            out, meta = await self.generate_json(
                sys_p, usr_p, schema, providers=fallback_chain
            )
            return out, _combine_meta([*metas, meta])

    async def generate_key_points(
        self,
        transcript: TranscriptResult,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[KeyPointsOutput, CallMeta]:
        return await self._run_with_adaptive_failover(
            transcript, build_key_points_prompt, KeyPointsOutput, is_cancelled=is_cancelled
        )

    async def generate_exam_points(
        self,
        transcript: TranscriptResult,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[ExamPointsOutput, CallMeta]:
        return await self._run_with_adaptive_failover(
            transcript, build_exam_points_prompt, ExamPointsOutput, is_cancelled=is_cancelled
        )

    async def generate_si_digest(
        self,
        transcript: TranscriptResult,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[SIDigestOutput, CallMeta]:
        return await self._run_with_adaptive_failover(
            transcript, build_si_digest_prompt, SIDigestOutput, is_cancelled=is_cancelled
        )

    async def generate_translation_fa(
        self,
        transcript: TranscriptResult,
        title_fa: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[TranslationOutput, CallMeta]:
        chunks = chunk_segments(
            transcript.segments,
            target_tokens=max(1000, min(self.chunk_target_tokens // 2, 4500)),
            overlap_tokens=0,
        )
        if not chunks:
            return TranslationOutput(title_fa=title_fa, paragraphs=[]), CallMeta("none", "none", 0, 0, 0)

        sem = asyncio.Semaphore(self.max_concurrency)

        async def _translate_one(idx: int, ch):
            if is_cancelled is not None and is_cancelled():
                raise asyncio.CancelledError()
            async with sem:
                if is_cancelled is not None and is_cancelled():
                    raise asyncio.CancelledError()
                sys_p, usr_p = build_translation_prompt(
                    ch.text, transcript.detected_lang, TranslationChunkOutput
                )
                tr_chunk, meta = await self.generate_json(sys_p, usr_p, TranslationChunkOutput)
                return idx, tr_chunk.paragraphs, meta

        results = await asyncio.gather(*[_translate_one(i, ch) for i, ch in enumerate(chunks)])
        results.sort(key=lambda r: r[0])
        paragraphs = []
        metas: list[CallMeta] = []
        for _idx, paras, meta in results:
            metas.append(meta)
            paragraphs.extend(paras)
        return TranslationOutput(title_fa=title_fa, paragraphs=paragraphs), _combine_meta(metas)

    async def generate_quiz(self, transcript: TranscriptResult) -> tuple[QuizOutput, CallMeta]:
        return await self._run_with_adaptive_failover(transcript, build_quiz_prompt, QuizOutput)

    async def generate_cheat_sheet(
        self, transcript: TranscriptResult
    ) -> tuple[CheatSheetOutput, CallMeta]:
        return await self._run_with_adaptive_failover(
            transcript, build_cheat_sheet_prompt, CheatSheetOutput
        )

    async def answer_lecture_question(
        self,
        transcript: TranscriptResult,
        question: str,
        history: list[tuple[str, str]],
    ) -> tuple[LectureAnswerOutput, CallMeta]:
        return await self._run_with_adaptive_failover(
            transcript,
            lambda ctx, lang, schema: build_lecture_qa_prompt(ctx, lang, question, history, schema),
            LectureAnswerOutput,
        )

    async def generate_anki_cards(
        self, transcript: TranscriptResult
    ) -> tuple[AnkiDeckOutput, CallMeta]:
        return await self._run_with_adaptive_failover(
            transcript, build_anki_prompt, AnkiDeckOutput
        )


def _combine_meta(metas: list[CallMeta]) -> CallMeta:
    if not metas:
        return CallMeta("unknown", "unknown", 0, 0, 0)
    last = metas[-1]
    return CallMeta(
        provider=last.provider,
        model_id=last.model_id,
        input_tokens=sum(m.input_tokens for m in metas),
        output_tokens=sum(m.output_tokens for m in metas),
        latency_ms=sum(m.latency_ms for m in metas),
    )
