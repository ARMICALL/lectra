"""Explicit lecture processing state machine with L1/L2 caching, singleflight, and temp cleanup."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from lectra.asr.base import STTAdapter, TranscriptResult, TranscriptSegment
from lectra.cache.content_cache import SingleflightRegistry
from lectra.db.repository import Repository, compute_l2_cache_key, compute_sha256_text
from lectra.export.formatter import artifact_to_markdown
from lectra.ingestion.models import IngestionError, ResolvedMedia
from lectra.llm.prompts import PROMPT_VERSION
from lectra.llm.router import LLMAllProvidersFailedError, LLMRouter
from lectra.llm.telemetry import estimate_cost_usd, format_job_usage_log
from lectra.security.file_check import safe_rmtree, sha256_file
from lectra.security.url_policy import sanitize_log_detail

logger = logging.getLogger(__name__)

StatusCallback = Callable[[str, float, str], Awaitable[None]]


class MediaResolver(Protocol):
    async def resolve_and_download(
        self,
        url: str,
        job_dir: Path,
        on_progress: Callable[[float, str], Awaitable[None]] | None = None,
    ) -> ResolvedMedia: ...


class AudioNormalizer(Protocol):
    async def normalize_to_wav(self, input_path: Path, wav_path: Path) -> float: ...


@dataclass(frozen=True)
class PipelineJobInput:
    job_id: int
    user_id: int
    chat_id: int
    source_type: str  # 'url' | 'upload'
    url: str | None = None
    canonical_url_hash: str | None = None
    is_public_url: bool = True
    upload_fetcher: Callable[[Path], Awaitable[ResolvedMedia]] | None = None
    title_hint: str | None = None
    content_cache_key: str | None = None
    singleflight_future: asyncio.Future[bool] | None = None


@dataclass(frozen=True)
class PipelineJobResult:
    job_id: int
    state: str
    transcript_id: int | None
    detected_lang: str | None
    duration_sec: float
    cache_hit_level: int
    has_llm_artifacts: bool
    key_points_json: dict[str, Any] | None
    error_code: str | None = None


@dataclass
class StageTimings:
    download_s: float = 0.0
    ffmpeg_s: float = 0.0
    asr_s: float = 0.0
    llm_s: float = 0.0
    backend: str = "cache"


def _row_to_transcript_result(row: dict[str, Any]) -> TranscriptResult:
    raw_segs = json.loads(row["segments_json"]) if row.get("segments_json") else []
    segments = [TranscriptSegment.model_validate(s) for s in raw_segs]
    return TranscriptResult(
        detected_lang=str(row["detected_lang"]),
        lang_confidence=row.get("lang_confidence"),
        duration_sec=float(row["duration_sec"]),
        text=str(row["plain_text"]),
        segments=segments,
        word_count=int(row["word_count"]),
        processing_ms=int(row["processing_ms"]),
        asr_backend=str(row["asr_backend"]),
        asr_model=str(row["asr_model"]),
    )


class LecturePipeline:
    def __init__(
        self,
        *,
        repo: Repository,
        resolver: MediaResolver,
        normalizer: AudioNormalizer,
        asr: STTAdapter,
        llm_router: LLMRouter,
        tmp_root: Path,
        max_concurrent_jobs: int = 1,
        content_cache_enabled: bool = True,
        content_cache_version: str = "v1",
        singleflight: SingleflightRegistry | None = None,
        pricing_overrides: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        self.repo = repo
        self.resolver = resolver
        self.normalizer = normalizer
        self.asr = asr
        self.llm_router = llm_router
        self.tmp_root = Path(tmp_root)
        self.content_cache_enabled = content_cache_enabled
        self.content_cache_version = content_cache_version
        self.singleflight = singleflight
        self.pricing_overrides = pricing_overrides or {}
        self._sem = asyncio.Semaphore(max(1, max_concurrent_jobs))
        self._inflight_urls: dict[str, asyncio.Future[int]] = {}
        self._inflight_lock = asyncio.Lock()

    async def _emit(
        self, on_status: StatusCallback | None, state: str, pct: float = 0.0, detail: str = ""
    ) -> None:
        if on_status is not None:
            try:
                await on_status(state, pct, detail)
            except Exception:
                logger.debug("Progress callback failed", exc_info=True)

    async def _safe_refund(self, job_id: int, user_id: int) -> None:
        job = await self.repo.get_job(job_id)
        if job and job.get("quota_charged"):
            await self.repo.refund_quota(user_id)

    async def _fail_job(
        self,
        job_id: int,
        user_id: int,
        code: str,
        detail: str,
        on_status: StatusCallback | None,
        *,
        source_domain: str = "unknown",
    ) -> PipelineJobResult:
        safe_detail = sanitize_log_detail(detail)
        logger.warning(
            "Job %s FAILED domain=%s code=%s detail=%s",
            job_id,
            source_domain,
            code,
            safe_detail,
        )
        await self.repo.update_job_state(
            job_id, "FAILED", error_code=code, error_detail_safe=safe_detail
        )
        await self._safe_refund(job_id, user_id)
        await self._emit(on_status, "FAILED", 0.0, code)
        return PipelineJobResult(
            job_id=job_id,
            state="FAILED",
            transcript_id=None,
            detected_lang=None,
            duration_sec=0.0,
            cache_hit_level=0,
            has_llm_artifacts=False,
            key_points_json=None,
            error_code=code,
        )

    async def _produce_transcript_for_job(
        self,
        item: PipelineJobInput,
        on_status: StatusCallback | None,
        timings: StageTimings | None = None,
    ) -> tuple[int, bool]:
        """Runs resolve -> normalize -> ASR inside semaphore + guaranteed temp cleanup.

        Returns (transcript_id, was_cache_hit).
        """
        job_dir = self.tmp_root / f"job_{item.job_id}"
        wav_path = job_dir / "normalized_16k_mono.wav"
        raw_path: Path | None = None
        try:
            async with self._sem:
                job_dir.mkdir(parents=True, exist_ok=True)
                await self.repo.update_job_state(item.job_id, "RESOLVING")
                await self._emit(on_status, "RESOLVING", 5.0)

                t_dl = time.monotonic()
                if item.source_type == "url":
                    assert item.url is not None
                    media = await self.resolver.resolve_and_download(item.url, job_dir)
                else:
                    assert item.upload_fetcher is not None
                    media = await item.upload_fetcher(job_dir)
                    await self.repo.clear_telegram_file_id(item.job_id)
                if timings is not None:
                    timings.download_s = time.monotonic() - t_dl

                # Subtitle-first fast path: bypass FFmpeg normalization & Whisper ASR completely.
                if media.pre_extracted_transcript is not None:
                    sub_tr = media.pre_extracted_transcript
                    if timings is not None:
                        timings.backend = sub_tr.asr_backend
                    scope_owner = None if item.is_public_url else item.user_id
                    pseudo_sha = compute_sha256_text(
                        f"subs|{item.canonical_url_hash or item.job_id}|{sub_tr.text}"
                    )
                    segments_json = json.dumps(
                        [s.model_dump() for s in sub_tr.segments], ensure_ascii=False
                    )
                    transcript_id = await self.repo.save_transcript(
                        audio_sha256=pseudo_sha,
                        scope_owner_id=scope_owner,
                        canonical_url_hash=item.canonical_url_hash if item.is_public_url else None,
                        source_domain=media.source_domain,
                        title=item.title_hint or media.title,
                        duration_sec=sub_tr.duration_sec or (media.duration_sec or 0.0),
                        detected_lang=sub_tr.detected_lang,
                        lang_confidence=sub_tr.lang_confidence,
                        asr_backend=sub_tr.asr_backend,
                        asr_model=sub_tr.asr_model,
                        plain_text=sub_tr.text,
                        segments_json=segments_json,
                        word_count=sub_tr.word_count,
                        processing_ms=sub_tr.processing_ms,
                    )
                    return transcript_id, False

                raw_path = media.local_path
                assert raw_path is not None

                await self.repo.update_job_state(item.job_id, "NORMALIZING")
                await self._emit(on_status, "NORMALIZING", 25.0)
                t_ff = time.monotonic()
                duration_sec = await self.normalizer.normalize_to_wav(raw_path, wav_path)
                if timings is not None:
                    timings.ffmpeg_s = time.monotonic() - t_ff

                # Delete raw media immediately BEFORE ASR starts to halve peak disk usage.
                if raw_path is not None and raw_path.exists():
                    raw_path.unlink(missing_ok=True)
                    raw_path = None

                audio_sha = await asyncio.to_thread(sha256_file, wav_path)
                scope_owner = None if item.is_public_url else item.user_id

                # L1 check by normalized audio SHA-256 (privacy-scoped!)
                cached = await self.repo.find_transcript_by_audio(
                    audio_sha, self.asr.model_name, owner_id=scope_owner
                )
                if cached is not None:
                    wav_path.unlink(missing_ok=True)
                    return int(cached["id"]), True

                await self.repo.update_job_state(item.job_id, "TRANSCRIBING")
                await self._emit(on_status, "TRANSCRIBING", 35.0)

                async def _asr_prog(pct: float, _stage: str) -> None:
                    mapped = 35.0 + (max(0.0, min(100.0, pct)) * 0.45)
                    await self._emit(on_status, "TRANSCRIBING", mapped)

                t_asr = time.monotonic()
                result = await self.asr.transcribe(wav_path, on_progress=_asr_prog)
                if timings is not None:
                    timings.asr_s = time.monotonic() - t_asr
                    timings.backend = result.asr_backend
                wav_path.unlink(missing_ok=True)

                effective_duration = result.duration_sec or duration_sec
                segments_json = json.dumps(
                    [s.model_dump() for s in result.segments], ensure_ascii=False
                )
                transcript_id = await self.repo.save_transcript(
                    audio_sha256=audio_sha,
                    scope_owner_id=scope_owner,
                    canonical_url_hash=item.canonical_url_hash if item.is_public_url else None,
                    source_domain=media.source_domain,
                    title=item.title_hint or media.title,
                    duration_sec=effective_duration,
                    detected_lang=result.detected_lang,
                    lang_confidence=result.lang_confidence,
                    asr_backend=result.asr_backend,
                    asr_model=result.asr_model,
                    plain_text=result.text,
                    segments_json=segments_json,
                    word_count=result.word_count,
                    processing_ms=result.processing_ms,
                )
                return transcript_id, False
        finally:
            safe_rmtree(job_dir)

    async def _acquire_transcript_singleflight(
        self,
        item: PipelineJobInput,
        on_status: StatusCallback | None,
        timings: StageTimings | None = None,
    ) -> tuple[int, int]:
        """Returns (transcript_id, cache_hit_level 0|1)."""
        # 1) Direct L1 public canonical URL lookup
        if item.is_public_url and item.canonical_url_hash:
            hit = await self.repo.find_transcript_by_url_hash(
                item.canonical_url_hash, self.asr.model_name
            )
            if hit is not None:
                return int(hit["id"]), 1

        if not (item.is_public_url and item.canonical_url_hash):
            tid, was_hit = await self._produce_transcript_for_job(item, on_status, timings=timings)
            return tid, (1 if was_hit else 0)

        key = item.canonical_url_hash
        leader = False
        async with self._inflight_lock:
            fut = self._inflight_urls.get(key)
            if fut is None:
                fut = asyncio.get_running_loop().create_future()
                self._inflight_urls[key] = fut
                leader = True

        if not leader:
            await self._emit(on_status, "TRANSCRIBING", 40.0, "waiting_shared")
            tid = await asyncio.shield(fut)
            return tid, 1

        try:
            tid, was_hit = await self._produce_transcript_for_job(item, on_status, timings=timings)
            if not fut.done():
                fut.set_result(tid)
            return tid, (1 if was_hit else 0)
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
                # Mark exception retrieved so asyncio does not warn when no secondary waiter
                # awaits fut; any concurrent waiters still receive exc via asyncio.shield(fut).
                fut.exception()
            raise
        finally:
            async with self._inflight_lock:
                if self._inflight_urls.get(key) is fut:
                    self._inflight_urls.pop(key, None)

    async def _log_usage(
        self,
        *,
        task_mode: str,
        meta,
        user_id: int | None,
        job_id: int | None,
        transcript_id: int,
    ) -> None:
        cost = estimate_cost_usd(
            meta.provider,
            meta.model_id,
            meta.input_tokens,
            meta.output_tokens,
            self.pricing_overrides,
        )
        await self.repo.record_llm_usage(
            task_mode=task_mode,
            provider=meta.provider,
            model_id=meta.model_id,
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            est_cost_usd=cost,
            latency_ms=meta.latency_ms,
            user_id=user_id,
            job_id=job_id,
            transcript_id=transcript_id,
        )

    async def generate_llm_artifacts(
        self,
        transcript_id: int,
        *,
        user_id: int | None = None,
        job_id: int | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[bool, int, dict[str, Any] | None]:
        """Generates missing L2-cached LLM artifacts. Returns (ok, cache_hit_level, key_points_json)."""
        row = await self.repo.get_transcript(transcript_id)
        if row is None:
            return False, 0, None
        tr = _row_to_transcript_result(row)
        t_sha = str(row["transcript_sha256"])

        all_hit = True
        key_points_json: dict[str, Any] | None = None

        # key_points
        kp_key = compute_l2_cache_key(t_sha, PROMPT_VERSION, "key_points", "fa")
        kp_row = await self.repo.find_artifact(kp_key)
        if kp_row:
            key_points_json = json.loads(kp_row["content_json"]) if kp_row.get("content_json") else None
        else:
            all_hit = False
            kp, meta = await self.llm_router.generate_key_points(tr, is_cancelled=is_cancelled)
            key_points_json = kp.model_dump()
            await self.repo.save_artifact(
                cache_key=kp_key,
                transcript_id=transcript_id,
                task_mode="key_points",
                prompt_version=PROMPT_VERSION,
                target_lang="fa",
                provider=meta.provider,
                model_id=meta.model_id,
                content_md=artifact_to_markdown("key_points", key_points_json),
                content_json=json.dumps(key_points_json, ensure_ascii=False),
                input_tokens=meta.input_tokens,
                output_tokens=meta.output_tokens,
                latency_ms=meta.latency_ms,
            )
            await self._log_usage(
                task_mode="key_points",
                meta=meta,
                user_id=user_id,
                job_id=job_id,
                transcript_id=transcript_id,
            )

        # exam_points
        ex_key = compute_l2_cache_key(t_sha, PROMPT_VERSION, "exam_points", "fa")
        if not await self.repo.find_artifact(ex_key):
            all_hit = False
            ex, meta = await self.llm_router.generate_exam_points(tr, is_cancelled=is_cancelled)
            ex_json = ex.model_dump()
            await self.repo.save_artifact(
                cache_key=ex_key,
                transcript_id=transcript_id,
                task_mode="exam_points",
                prompt_version=PROMPT_VERSION,
                target_lang="fa",
                provider=meta.provider,
                model_id=meta.model_id,
                content_md=artifact_to_markdown("exam_points", ex_json),
                content_json=json.dumps(ex_json, ensure_ascii=False),
                input_tokens=meta.input_tokens,
                output_tokens=meta.output_tokens,
                latency_ms=meta.latency_ms,
            )
            await self._log_usage(
                task_mode="exam_points",
                meta=meta,
                user_id=user_id,
                job_id=job_id,
                transcript_id=transcript_id,
            )

        # si_digest
        si_key = compute_l2_cache_key(t_sha, PROMPT_VERSION, "si_digest", "fa")
        if not await self.repo.find_artifact(si_key):
            all_hit = False
            si, meta = await self.llm_router.generate_si_digest(tr, is_cancelled=is_cancelled)
            si_json = si.model_dump()
            await self.repo.save_artifact(
                cache_key=si_key,
                transcript_id=transcript_id,
                task_mode="si_digest",
                prompt_version=PROMPT_VERSION,
                target_lang="fa",
                provider=meta.provider,
                model_id=meta.model_id,
                content_md=artifact_to_markdown("si_digest", si_json),
                content_json=json.dumps(si_json, ensure_ascii=False),
                input_tokens=meta.input_tokens,
                output_tokens=meta.output_tokens,
                latency_ms=meta.latency_ms,
            )
            await self._log_usage(
                task_mode="si_digest",
                meta=meta,
                user_id=user_id,
                job_id=job_id,
                transcript_id=transcript_id,
            )

        # translation_fa (only for non-Persian lectures)
        if not tr.detected_lang.lower().startswith("fa"):
            fa_key = compute_l2_cache_key(t_sha, PROMPT_VERSION, "translation_fa", "fa")
            if not await self.repo.find_artifact(fa_key):
                all_hit = False
                title_fa = (key_points_json or {}).get("title_fa", row.get("title") or "ترجمه جلسه")
                tr_fa, meta = await self.llm_router.generate_translation_fa(
                    tr, title_fa, is_cancelled=is_cancelled
                )
                tr_fa_json = tr_fa.model_dump()
                await self.repo.save_artifact(
                    cache_key=fa_key,
                    transcript_id=transcript_id,
                    task_mode="translation_fa",
                    prompt_version=PROMPT_VERSION,
                    target_lang="fa",
                    provider=meta.provider,
                    model_id=meta.model_id,
                    content_md=artifact_to_markdown("translation_fa", tr_fa_json),
                    content_json=json.dumps(tr_fa_json, ensure_ascii=False),
                    input_tokens=meta.input_tokens,
                    output_tokens=meta.output_tokens,
                    latency_ms=meta.latency_ms,
                )
                await self._log_usage(
                    task_mode="translation_fa",
                    meta=meta,
                    user_id=user_id,
                    job_id=job_id,
                    transcript_id=transcript_id,
                )

        return True, (2 if all_hit else 0), key_points_json

    async def _populate_content_cache(
        self, cache_key: str, transcript_id: int
    ) -> bool:
        t_row = await self.repo.get_transcript(transcript_id)
        if t_row is None:
            return False
        bundle: dict[str, Any] = {}
        for mode in ("key_points", "exam_points", "si_digest", "translation_fa"):
            art = await self.repo.get_artifact_for_transcript(transcript_id, mode)
            if art and art.get("content_json"):
                try:
                    bundle[mode] = json.loads(str(art["content_json"]))
                except json.JSONDecodeError:
                    pass
        study_map = await self.repo.get_study_artifacts_map(transcript_id)
        for kind, raw in study_map.items():
            try:
                bundle[kind] = json.loads(raw)
            except json.JSONDecodeError:
                pass
        if "key_points" not in bundle:
            return False
        title = str((bundle.get("key_points") or {}).get("title_fa") or t_row.get("title") or "")
        await self.repo.upsert_content_cache(
            cache_key=cache_key,
            pipeline_version=self.content_cache_version,
            source_title=title,
            duration_sec=float(t_row.get("duration_sec") or 0.0),
            language=str(t_row.get("detected_lang") or "fa"),
            transcript_text=str(t_row.get("plain_text") or ""),
            transcript_json=str(t_row.get("segments_json") or "[]"),
            summary_json=json.dumps(bundle, ensure_ascii=False),
        )
        return True

    async def _resolve_singleflight(self, item: PipelineJobInput, populated: bool) -> None:
        if (
            self.singleflight is not None
            and item.content_cache_key is not None
            and item.singleflight_future is not None
        ):
            await self.singleflight.resolve(
                (item.content_cache_key, self.content_cache_version),
                item.singleflight_future,
                populated=populated,
            )

    async def run_job(
        self,
        item: PipelineJobInput,
        on_status: StatusCallback | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> PipelineJobResult:
        populated_cache = False
        try:
            res = await self._run_job_inner(item, on_status=on_status, is_cancelled=is_cancelled)
            if (
                self.content_cache_enabled
                and item.content_cache_key
                and res.state == "COMPLETED"
                and res.has_llm_artifacts
                and res.transcript_id is not None
            ):
                populated_cache = await self._populate_content_cache(
                    item.content_cache_key, res.transcript_id
                )
            return res
        finally:
            await self._resolve_singleflight(item, populated=populated_cache)

    async def _run_job_inner(
        self,
        item: PipelineJobInput,
        on_status: StatusCallback | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> PipelineJobResult:
        t_total = time.monotonic()
        timings = StageTimings()
        source_domain = (
            (urlparse(item.url).hostname or "unknown").lower()
            if item.source_type == "url" and item.url
            else "telegram_upload"
        )
        try:
            transcript_id, l1_level = await self._acquire_transcript_singleflight(
                item, on_status, timings=timings
            )
        except asyncio.CancelledError:
            await self.repo.cancel_job_atomic(item.job_id, item.user_id)
            raise
        except IngestionError as exc:
            return await self._fail_job(
                item.job_id,
                item.user_id,
                exc.code,
                exc.message,
                on_status,
                source_domain=source_domain,
            )
        except Exception as exc:
            code = getattr(exc, "code", "ASR_FAILED")
            logger.exception("Job %s failed before LLM stage (domain=%s)", item.job_id, source_domain)
            return await self._fail_job(
                item.job_id,
                item.user_id,
                str(code),
                f"{type(exc).__name__}: {exc}",
                on_status,
                source_domain=source_domain,
            )

        await self.repo.update_job_state(
            item.job_id, "PROCESSING_LLM", transcript_id=transcript_id, cache_hit_level=l1_level
        )
        await self._emit(on_status, "PROCESSING_LLM", 85.0)

        t_row = await self.repo.get_transcript(transcript_id)
        detected_lang = str(t_row["detected_lang"]) if t_row else "fa"
        duration_sec = float(t_row["duration_sec"]) if t_row else 0.0

        try:
            t_llm = time.monotonic()
            _ok, l2_level, kp_json = await self.generate_llm_artifacts(
                transcript_id,
                user_id=item.user_id,
                job_id=item.job_id,
                is_cancelled=is_cancelled,
            )
            timings.llm_s = time.monotonic() - t_llm
            hit_level = 2 if (l1_level > 0 and l2_level == 2) else l1_level
            await self.repo.update_job_state(
                item.job_id,
                "COMPLETED",
                transcript_id=transcript_id,
                cache_hit_level=hit_level,
            )
            await self._emit(on_status, "COMPLETED", 100.0)
            usage_tot = await self.repo.get_job_usage_totals(item.job_id)
            logger.info(
                "%s",
                format_job_usage_log(
                    item.job_id,
                    usage_tot["provider"],
                    usage_tot["model_id"],
                    usage_tot["in_tok"],
                    usage_tot["out_tok"],
                    usage_tot["est_cost_usd"],
                ),
            )
            logger.info(
                "Job %d timings: backend=%s cache_l=%d download_s=%.2f ffmpeg_s=%.2f asr_s=%.2f llm_s=%.2f total_s=%.2f",
                item.job_id,
                timings.backend,
                hit_level,
                timings.download_s,
                timings.ffmpeg_s,
                timings.asr_s,
                timings.llm_s,
                time.monotonic() - t_total,
            )
            return PipelineJobResult(
                job_id=item.job_id,
                state="COMPLETED",
                transcript_id=transcript_id,
                detected_lang=detected_lang,
                duration_sec=duration_sec,
                cache_hit_level=hit_level,
                has_llm_artifacts=True,
                key_points_json=kp_json,
            )
        except asyncio.CancelledError:
            await self.repo.cancel_job_atomic(item.job_id, item.user_id)
            raise
        except LLMAllProvidersFailedError as exc:
            logger.warning("Job %s completed without LLM artifacts: %s", item.job_id, exc)
            await self.repo.update_job_state(
                item.job_id,
                "COMPLETED",
                transcript_id=transcript_id,
                cache_hit_level=l1_level,
                error_code="LLM_UNAVAILABLE",
                error_detail_safe="All LLM providers unavailable",
            )
            await self._safe_refund(item.job_id, item.user_id)
            await self._emit(on_status, "COMPLETED", 100.0, "LLM_UNAVAILABLE")
            return PipelineJobResult(
                job_id=item.job_id,
                state="COMPLETED",
                transcript_id=transcript_id,
                detected_lang=detected_lang,
                duration_sec=duration_sec,
                cache_hit_level=l1_level,
                has_llm_artifacts=False,
                key_points_json=None,
                error_code="LLM_UNAVAILABLE",
            )
