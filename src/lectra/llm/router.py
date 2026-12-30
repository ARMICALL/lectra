"""Provider-agnostic LLMRouter with 429 exponential backoff, failover, and Map-Reduce orchestration."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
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
        if name == "gemini" and settings.gemini_api_key_list:
            providers.append(
                GeminiProvider(
                    api_keys=settings.gemini_api_key_list,
                    model_id=settings.gemini_model,
                    fallback_model_id=settings.gemini_fallback_model,
                    timeout_sec=settings.gemini_timeout_sec,
                    proxy_url=_proxy_for("https://generativelanguage.googleapis.com"),
                    key_cooldown_sec=settings.llm_rate_limit_cooldown_sec,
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
                    timeout_sec=settings.groq_timeout_sec,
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
                    timeout_sec=settings.openrouter_timeout_sec,
                    proxy_url=_proxy_for(base),
                )
            )
        elif name == "avalai" and settings.avalai_api_key.strip():
            base = settings.avalai_base_url.strip().rstrip("/")
            avalai_proxy = proxy if (settings.avalai_use_proxy and proxy) else ""
            providers.append(
                OpenAICompatibleProvider(
                    name="avalai",
                    base_url=base,
                    api_key=settings.avalai_api_key.strip(),
                    model_id=settings.avalai_model.strip(),
                    timeout_sec=settings.avalai_timeout_sec,
                    proxy_url=avalai_proxy,
                )
            )
        elif name == "freemodel" and settings.freemodel_in_api_key.strip():
            base = settings.freemodel_base_url.strip().rstrip("/")
            providers.append(
                OpenAICompatibleProvider(
                    name="freemodel",
                    base_url=base,
                    api_key=settings.freemodel_in_api_key.strip(),
                    model_id=settings.freemodel_model.strip(),
                    timeout_sec=settings.freemodel_timeout_sec,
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
_MAX_CONCURRENCY_BY_PROVIDER = {"freemodel": 3}
_COOLDOWN_STATUS_CODES = frozenset({401, 402, 403})


def _trim_text_ratio(text: str, ratio: float = 0.6) -> str:
    """Trims text cleanly to ~ratio length at a line or word boundary."""
    stripped = (text or "").strip()
    target = max(120, int(len(stripped) * ratio))
    if len(stripped) <= target:
        return stripped
    cut = stripped[:target]
    nl = cut.rfind("\n")
    if nl > int(target * 0.65):
        return cut[:nl].rstrip()
    sp = cut.rfind(" ")
    if sp > int(target * 0.65):
        return cut[:sp].rstrip()
    return cut.rstrip()


class LLMRouter:
    def __init__(
        self,
        providers: list[LLMProvider],
        *,
        max_retries: int = 1,
        base_delay_sec: float = 0.5,
        chunk_target_tokens: int = 16000,
        fallback_chunk_target_tokens: int = 2000,
        freemodel_chunk_target_tokens: int = 5500,
        chunk_overlap_tokens: int = 250,
        max_concurrency: int = 3,
        cooldown_sec: float = 60.0,
        groq_pacing_sec: float = 0.6,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.providers = list(providers)
        self.max_retries = max_retries
        self.base_delay_sec = base_delay_sec
        self.chunk_target_tokens = chunk_target_tokens
        self.fallback_chunk_target_tokens = fallback_chunk_target_tokens
        self.freemodel_chunk_target_tokens = freemodel_chunk_target_tokens
        self.chunk_overlap_tokens = chunk_overlap_tokens
        self.max_concurrency = max(1, min(8, max_concurrency))
        self.cooldown_sec = max(0.0, cooldown_sec)
        self.groq_pacing_sec = max(0.0, groq_pacing_sec)
        self._clock = clock
        self._cooldown_until: dict[str, float] = {}
        logger.info(
            "LLMRouter initialized: order=%s models=%s chunk_target=%d fallback_chunk_target=%d max_concurrency=%d cooldown_s=%.0f",
            [p.name for p in self.providers],
            [p.model_id for p in self.providers],
            self.chunk_target_tokens,
            self.fallback_chunk_target_tokens,
            self.max_concurrency,
            self.cooldown_sec,
        )

    def _is_on_cooldown(self, provider_name: str) -> bool:
        until = self._cooldown_until.get(provider_name, 0.0)
        if until <= 0.0:
            return False
        if self._clock() >= until:
            self._cooldown_until.pop(provider_name, None)
            return False
        return True

    def _mark_cooldown(
        self,
        provider_name: str,
        retry_after_sec: float | None = None,
        *,
        reason: str = "429",
    ) -> None:
        wait = max(self.cooldown_sec, retry_after_sec or 0.0)
        if wait > 0:
            self._cooldown_until[provider_name] = self._clock() + wait
            logger.warning("LLM provider %s placed on %.0fs %s cooldown", provider_name, wait, reason)

    def _ordered_chain(self, providers: list[LLMProvider] | None = None) -> list[LLMProvider]:
        base = list(providers) if providers is not None else list(self.providers)
        healthy = [p for p in base if not self._is_on_cooldown(p.name)]
        cooling = [p for p in base if self._is_on_cooldown(p.name)]
        # Prefer healthy providers first; fall back to cooling ones only if all are cooling.
        return healthy if healthy else cooling

    def _effective_chunk_target(self, provider: LLMProvider) -> int:
        if provider.name in _TIGHT_TPM_PROVIDERS:
            return min(self.chunk_target_tokens, self.fallback_chunk_target_tokens, 2800)
        if provider.name == "freemodel":
            return min(self.chunk_target_tokens, self.freemodel_chunk_target_tokens)
        return self.chunk_target_tokens

    def _effective_concurrency(self, chain: list[LLMProvider]) -> int:
        if chain:
            name = chain[0].name
            if name in _TIGHT_TPM_PROVIDERS:
                return 1
            if name in _MAX_CONCURRENCY_BY_PROVIDER:
                return min(self.max_concurrency, _MAX_CONCURRENCY_BY_PROVIDER[name])
        return self.max_concurrency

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
                    model_id=usage.model_id or provider.model_id,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    latency_ms=usage.latency_ms,
                )
            except LLMRateLimitError as exc:
                last_err = exc
                self._mark_cooldown(provider.name, exc.retry_after_sec)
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
            except LLMProviderError as exc:
                if getattr(exc, "status_code", None) in _COOLDOWN_STATUS_CODES:
                    self._mark_cooldown(provider.name, reason=f"HTTP {exc.status_code}")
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
        has_outer_fallback: bool = False,
    ) -> tuple[T, CallMeta]:
        chain = self._ordered_chain(providers)
        if not chain:
            raise LLMAllProvidersFailedError("No LLM providers configured")

        last_err: Exception | None = None
        for idx, provider in enumerate(chain):
            has_fallback = idx < len(chain) - 1
            try:
                return await self._call_single_provider(
                    provider,
                    system_prompt,
                    user_prompt,
                    schema,
                    has_fallback=(has_fallback or has_outer_fallback),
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
                elif has_outer_fallback:
                    logger.warning(
                        "LLM provider %s failed (status=%s, reason=%s); outer failover pending",
                        provider.name,
                        status if status is not None else "unknown",
                        exc,
                    )
                else:
                    logger.warning(
                        "LLM provider %s failed with no fallback remaining (status=%s, reason=%s)",
                        provider.name,
                        status if status is not None else "unknown",
                        exc,
                    )
        raise LLMAllProvidersFailedError(f"All LLM providers failed: {last_err}")

    async def _call_with_413_recovery(
        self,
        prompt_builder,
        context_text: str,
        detected_lang: str,
        schema: type[T],
        *,
        providers: list[LLMProvider] | None = None,
        has_outer_fallback: bool = False,
        max_trims: int = 2,
        trim_ratio: float = 0.6,
    ) -> tuple[T, CallMeta]:
        """Retries with trimmed context if any provider returns HTTP 413 Payload Too Large."""
        cur_text = context_text
        for trim_idx in range(max_trims + 1):
            sys_p, usr_p = prompt_builder(cur_text, detected_lang, schema)
            try:
                return await self.generate_json(
                    sys_p,
                    usr_p,
                    schema,
                    providers=providers,
                    has_outer_fallback=has_outer_fallback,
                )
            except LLMAllProvidersFailedError as exc:
                is_413 = "413" in str(exc)
                if not is_413 or trim_idx >= max_trims:
                    raise
                trimmed = _trim_text_ratio(cur_text, trim_ratio)
                if len(trimmed) >= len(cur_text):
                    raise
                logger.warning(
                    "HTTP 413 payload too large; trimming context from %d to %d chars (attempt %d/%d)",
                    len(cur_text),
                    len(trimmed),
                    trim_idx + 1,
                    max_trims,
                )
                cur_text = trimmed
        raise LLMAllProvidersFailedError("All LLM providers failed after 413 trim retries")

    async def _prepare_context_text(
        self,
        transcript: TranscriptResult,
        *,
        target_tokens: int | None = None,
        providers: list[LLMProvider] | None = None,
        has_outer_fallback: bool = False,
        max_trims: int = 2,
        trim_ratio: float = 0.6,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[str, list[CallMeta]]:
        """Uses direct timestamped transcript when short, or Map-Reduce digest with pacing/413 recovery."""
        metas: list[CallMeta] = []
        full_formatted = (
            "\n\n".join(
                f"[{format_hhmmss(s.start_sec)}] {s.text.strip()}"
                for s in transcript.segments
                if s.text.strip()
            )
            or transcript.text
        )
        chain = self._ordered_chain(providers)
        effective_target = target_tokens or (
            self._effective_chunk_target(chain[0]) if chain else self.chunk_target_tokens
        )
        if estimate_tokens(full_formatted) <= effective_target:
            return full_formatted, metas

        chunks = chunk_segments(
            transcript.segments,
            target_tokens=effective_target,
            overlap_tokens=self.chunk_overlap_tokens,
        )
        if not chunks:
            return full_formatted, metas

        eff_concurrency = self._effective_concurrency(chain)
        is_tight = eff_concurrency == 1 and bool(chain) and chain[0].name in _TIGHT_TPM_PROVIDERS

        async def _digest_chunk(idx: int, ch) -> tuple[int, str, CallMeta]:
            if is_cancelled is not None and is_cancelled():
                raise asyncio.CancelledError()
            digest, meta = await self._call_with_413_recovery(
                lambda txt, lang, sc: build_chunk_digest_prompt(
                    txt, lang, ch.index, len(chunks), sc
                ),
                ch.text,
                transcript.detected_lang,
                ChunkDigestOutput,
                providers=providers,
                has_outer_fallback=has_outer_fallback,
                max_trims=max_trims,
                trim_ratio=trim_ratio,
            )
            part = (
                f"[{format_hhmmss(ch.start_sec)} - {format_hhmmss(ch.end_sec)}]\n"
                + json.dumps(digest.model_dump(), ensure_ascii=False)
            )
            return idx, part, meta

        if eff_concurrency == 1:
            results: list[tuple[int, str, CallMeta]] = []
            for i, ch in enumerate(chunks):
                if i > 0 and is_tight and self.groq_pacing_sec > 0:
                    await asyncio.sleep(self.groq_pacing_sec)
                results.append(await _digest_chunk(i, ch))
        else:
            sem = asyncio.Semaphore(eff_concurrency)

            async def _map_one(idx: int, ch) -> tuple[int, str, CallMeta]:
                async with sem:
                    return await _digest_chunk(idx, ch)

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
        """Provider-by-provider waterfall ensuring EVERY hop re-chunks to the target provider's budget."""
        chain = self._ordered_chain()
        if not chain:
            raise LLMAllProvidersFailedError("No LLM providers configured")
        if is_cancelled is not None and is_cancelled():
            raise asyncio.CancelledError()

        last_err: Exception | None = None
        prev_name = ""
        for idx, provider in enumerate(chain):
            if is_cancelled is not None and is_cancelled():
                raise asyncio.CancelledError()
            has_outer_fallback = idx < len(chain) - 1
            target = self._effective_chunk_target(provider)
            conc = self._effective_concurrency([provider])
            is_tight = provider.name in _TIGHT_TPM_PROVIDERS
            max_trims = 1 if is_tight else 2
            trim_ratio = 0.5 if is_tight else 0.6

            if idx > 0:
                logger.warning(
                    "LLM failover: %s (reason=%s) -> %s (re-chunking to %d tokens, concurrency=%d)",
                    prev_name,
                    last_err,
                    provider.name,
                    target,
                    conc,
                )
            try:
                ctx, metas = await self._prepare_context_text(
                    transcript,
                    target_tokens=target,
                    providers=[provider],
                    has_outer_fallback=has_outer_fallback,
                    max_trims=max_trims,
                    trim_ratio=trim_ratio,
                    is_cancelled=is_cancelled,
                )
                out, meta = await self._call_with_413_recovery(
                    prompt_builder,
                    ctx,
                    transcript.detected_lang,
                    schema,
                    providers=[provider],
                    has_outer_fallback=has_outer_fallback,
                    max_trims=max_trims,
                    trim_ratio=trim_ratio,
                )
                return out, _combine_meta([*metas, meta])
            except (LLMProviderError, LLMAllProvidersFailedError) as exc:
                last_err = exc
                prev_name = provider.name

        assert last_err is not None
        if isinstance(last_err, LLMAllProvidersFailedError):
            raise last_err
        raise LLMAllProvidersFailedError(f"All LLM providers failed: {last_err}") from last_err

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
        chain = self._ordered_chain()
        base_target = self._effective_chunk_target(chain[0]) if chain else self.fallback_chunk_target_tokens
        chunks = chunk_segments(
            transcript.segments,
            target_tokens=max(800, min(base_target, self.fallback_chunk_target_tokens)),
            overlap_tokens=0,
        )
        if not chunks:
            return TranslationOutput(title_fa=title_fa, paragraphs=[]), CallMeta("none", "none", 0, 0, 0)

        eff_concurrency = self._effective_concurrency(chain)
        is_tight = eff_concurrency == 1 and bool(chain) and chain[0].name in _TIGHT_TPM_PROVIDERS

        async def _translate_chunk(idx: int, ch):
            if is_cancelled is not None and is_cancelled():
                raise asyncio.CancelledError()
            tr_chunk, meta = await self._call_with_413_recovery(
                build_translation_prompt,
                ch.text,
                transcript.detected_lang,
                TranslationChunkOutput,
            )
            return idx, tr_chunk.paragraphs, meta

        if eff_concurrency == 1:
            results = []
            for i, ch in enumerate(chunks):
                if i > 0 and is_tight and self.groq_pacing_sec > 0:
                    await asyncio.sleep(self.groq_pacing_sec)
                results.append(await _translate_chunk(i, ch))
        else:
            sem = asyncio.Semaphore(eff_concurrency)

            async def _translate_one(idx: int, ch):
                async with sem:
                    return await _translate_chunk(idx, ch)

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
