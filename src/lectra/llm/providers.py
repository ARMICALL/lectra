"""LLM provider implementations: Gemini (google-genai >=3.8), OpenAI-compatible, and Mock."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class LLMProviderError(RuntimeError):
    """Generic transient or fatal LLM provider error."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LLMRateLimitError(LLMProviderError):
    """HTTP 429 / quota rate limit error carrying optional Retry-After."""

    def __init__(self, message: str, retry_after_sec: float | None = None) -> None:
        super().__init__(message, status_code=429)
        self.retry_after_sec = retry_after_sec


_STATUS_CODE_RE = re.compile(r"\b(401|402|403|408|413|429|500|502|503|504|529)\b")


def _extract_status_code(exc: Exception) -> int | None:
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 400 <= val <= 599:
            return val
    m = _STATUS_CODE_RE.search(str(exc))
    return int(m.group(1)) if m else None


@dataclass(frozen=True)
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    model_id: str | None = None


class LLMProvider(Protocol):
    name: str
    model_id: str

    async def generate_json(
        self, system_prompt: str, user_prompt: str, schema: type[T]
    ) -> tuple[T, LLMUsage]: ...


def _extract_json_text(raw: str) -> str:
    txt = (raw or "").strip()
    txt = _FENCE_RE.sub("", txt).strip()
    if txt.startswith("{") and txt.endswith("}"):
        return txt
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end != -1 and end > start:
        return txt[start : end + 1]
    return txt


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        return None


class GeminiProvider:
    """Uses modern google-genai Interactions API with multi-key rotation and model fallback."""

    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str = "",
        api_keys: list[str] | tuple[str, ...] | None = None,
        model_id: str = "gemini-2.5-flash",
        fallback_model_id: str = "gemini-2.5-flash-lite",
        timeout_sec: float = 90.0,
        proxy_url: str = "",
        sdk_attempts: int = 1,
        key_cooldown_sec: float = 60.0,
        auth_cooldown_sec: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        raw_keys: list[str] = []
        seen: set[str] = set()
        sources = list(api_keys) if api_keys else ([api_key] if api_key else [])
        for entry in sources:
            for part in (entry or "").split(","):
                stripped = part.strip().strip('"').strip("'").strip()
                if stripped and stripped not in seen:
                    seen.add(stripped)
                    raw_keys.append(stripped)
        self._keys: tuple[str, ...] = tuple(raw_keys)
        for i, key in enumerate(self._keys):
            if any(ch.isspace() for ch in key) or not key.startswith(("AIza", "AQ.")):
                logger.warning(
                    "gemini[key#%d] has unexpected key format (len=%d); expected AIza... or AQ....",
                    i + 1,
                    len(key),
                )
        self.api_key = self._keys[0] if self._keys else ""
        self.model_id = model_id
        self.fallback_model_id = (fallback_model_id or "").strip()
        self.timeout_sec = timeout_sec
        self.proxy_url = proxy_url
        # Disable google-genai's hidden 5-attempt / 60s exponential backoff; LLMRouter owns retries.
        self.sdk_attempts = max(1, sdk_attempts)
        self.key_cooldown_sec = max(0.0, key_cooldown_sec)
        self.auth_cooldown_sec = max(0.0, auth_cooldown_sec)
        self._clock = clock
        self._clients: dict[int, Any] = {}
        self._cursor = 0
        self._cooldowns: dict[tuple[int, str], float] = {}
        self._dead_keys: dict[int, float] = {}

    def _get_client(self, key_index: int = 0):
        if key_index not in self._clients:
            from google import genai

            http_options: dict = {
                "timeout": int(self.timeout_sec * 1000),
                "retry_options": {"attempts": self.sdk_attempts},
            }
            if self.proxy_url:
                http_options["async_client_args"] = {"proxy": self.proxy_url}
            self._clients[key_index] = genai.Client(
                api_key=self._keys[key_index], http_options=http_options
            )
        return self._clients[key_index]

    def _is_key_available(self, key_index: int, model: str) -> bool:
        now = self._clock()
        dead_until = self._dead_keys.get(key_index, 0.0)
        if dead_until > 0.0:
            if now < dead_until:
                return False
            self._dead_keys.pop(key_index, None)
        cd_until = self._cooldowns.get((key_index, model), 0.0)
        if cd_until > 0.0:
            if now < cd_until:
                return False
            self._cooldowns.pop((key_index, model), None)
        return True

    def _model_candidates(self) -> list[str]:
        models = [self.model_id]
        if self.fallback_model_id and self.fallback_model_id != self.model_id:
            models.append(self.fallback_model_id)
        return models

    async def _call_one(
        self,
        key_index: int,
        model: str,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
    ) -> tuple[T, LLMUsage]:
        label = f"gemini[key#{key_index + 1}]"
        t0 = time.monotonic()
        client = self._get_client(key_index)
        try:
            interaction = await client.aio.interactions.create(
                model=model,
                system_instruction=system_prompt,
                input=user_prompt,
                store=False,
                timeout=self.timeout_sec,
            )
        except TimeoutError as exc:
            raise LLMProviderError(
                f"{label} timed out after {self.timeout_sec:.0f}s",
                status_code=408,
            ) from exc
        except Exception as exc:
            status_code = _extract_status_code(exc)
            msg = str(exc)
            low = msg.lower()
            if status_code == 429 or "429" in msg or "resource_exhausted" in low or "rate limit" in low:
                raise LLMRateLimitError(f"{label} rate limited (429)") from exc
            if "timeout" in low or "timed out" in low:
                raise LLMProviderError(
                    f"{label} timed out ({type(exc).__name__})",
                    status_code=408,
                ) from exc
            if status_code is not None:
                raise LLMProviderError(
                    f"{label} request failed (HTTP {status_code}: {type(exc).__name__})",
                    status_code=status_code,
                ) from exc
            raise LLMProviderError(f"{label} request failed: {type(exc).__name__}") from exc

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        text = interaction.output_text or ""
        try:
            parsed = schema.model_validate_json(_extract_json_text(text))
        except Exception as exc:
            raise LLMProviderError(f"{label} invalid JSON output: {exc}") from exc

        usage_obj = getattr(interaction, "usage", None)
        in_tok = int(getattr(usage_obj, "total_input_tokens", 0) or 0) if usage_obj else 0
        out_tok = int(getattr(usage_obj, "total_output_tokens", 0) or 0) if usage_obj else 0
        return parsed, LLMUsage(
            input_tokens=in_tok,
            output_tokens=out_tok,
            latency_ms=elapsed_ms,
            model_id=model,
        )

    async def generate_json(
        self, system_prompt: str, user_prompt: str, schema: type[T]
    ) -> tuple[T, LLMUsage]:
        if not self._keys:
            raise LLMProviderError("Gemini API key missing", status_code=401)

        n_keys = len(self._keys)
        last_err: Exception | None = None
        saw_rate_limit = False

        for model in self._model_candidates():
            start = self._cursor
            for offset in range(n_keys):
                idx = (start + offset) % n_keys
                if not self._is_key_available(idx, model):
                    continue
                self._cursor = (idx + 1) % n_keys
                label = f"gemini[key#{idx + 1}]"
                logger.debug("LLM attempt %s model=%s", label, model)
                try:
                    return await self._call_one(idx, model, system_prompt, user_prompt, schema)
                except LLMRateLimitError as exc:
                    saw_rate_limit = True
                    last_err = exc
                    if self.key_cooldown_sec > 0:
                        self._cooldowns[(idx, model)] = self._clock() + self.key_cooldown_sec
                    logger.warning(
                        "%s model=%s hit 429; rotating (cooldown=%.0fs)",
                        label,
                        model,
                        self.key_cooldown_sec,
                    )
                except LLMProviderError as exc:
                    last_err = exc
                    if exc.status_code in (401, 403):
                        if self.auth_cooldown_sec > 0:
                            self._dead_keys[idx] = self._clock() + self.auth_cooldown_sec
                        logger.warning("%s auth error (HTTP %s); rotating", label, exc.status_code)
                    else:
                        logger.warning("%s model=%s failed (%s); rotating", label, model, exc)

        if saw_rate_limit or last_err is None:
            raise LLMRateLimitError("All Gemini keys/models rate limited (429)") from last_err
        raise last_err


class OpenAICompatibleProvider:
    """Async client for Groq, OpenRouter, FreeModel, AvalAI, or local Ollama OpenAI-compatible chat endpoints."""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str,
        model_id: str,
        timeout_sec: float = 90.0,
        proxy_url: str = "",
    ) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_id = model_id
        self.timeout_sec = timeout_sec
        self.proxy_url = proxy_url

    async def generate_json(
        self, system_prompt: str, user_prompt: str, schema: type[T]
    ) -> tuple[T, LLMUsage]:
        t0 = time.monotonic()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model_id,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        client_kwargs: dict = {
            "timeout": httpx.Timeout(
                connect=min(10.0, self.timeout_sec),
                read=self.timeout_sec,
                write=min(15.0, self.timeout_sec),
                pool=10.0,
            )
        }
        if self.proxy_url:
            client_kwargs["proxy"] = self.proxy_url
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.TimeoutException as exc:
            raise LLMProviderError(
                f"{self.name} timed out after {self.timeout_sec:.0f}s ({type(exc).__name__})",
                status_code=408,
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError(f"{self.name} HTTP error: {type(exc).__name__}") from exc

        if resp.status_code == 429:
            raise LLMRateLimitError(
                f"{self.name} rate limited",
                retry_after_sec=_parse_retry_after(resp.headers.get("Retry-After")),
            )
        if resp.status_code >= 400:
            raise LLMProviderError(
                f"{self.name} returned HTTP {resp.status_code}",
                status_code=resp.status_code,
            )

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        try:
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
            parsed = schema.model_validate_json(_extract_json_text(content))
        except Exception as exc:
            raise LLMProviderError(f"{self.name} invalid JSON response: {exc}") from exc

        usage = body.get("usage") or {}
        return parsed, LLMUsage(
            input_tokens=int(usage.get("prompt_tokens", 0) or 0),
            output_tokens=int(usage.get("completion_tokens", 0) or 0),
            latency_ms=elapsed_ms,
        )


class MockLLMProvider:
    """Deterministic offline provider for unit/integration tests and dry runs."""

    name = "mock"
    model_id = "mock-v1"

    async def generate_json(
        self, system_prompt: str, user_prompt: str, schema: type[T]
    ) -> tuple[T, LLMUsage]:
        sname = schema.__name__
        if sname == "KeyPointsOutput":
            data = {
                "title_fa": "تحلیل جلسه آموزشی",
                "executive_summary_fa": "تحلیل منسجم مفاهیم پایه، منطق درونی و روابط علت‌ومعلولی مطرح‌شده در این جلسه.",
                "learning_objectives": [
                    "درک سازوکار اصلی و منطق طراحی مبحث",
                    "تشخیص تمایزهای کلیدی و کاربرد عملی در مسائل امتحانی",
                ],
                "sections": [
                    {
                        "timestamp": "",
                        "heading": "مقدمه و تحلیل مفاهیم اصلی",
                        "body": "این بخش منطق پایه و دلیل استفاده از ساختار مطرح‌شده را به زبان علمی توضیح می‌دهد.",
                        "bullets": [
                            "منطق اصلی: کاهش پیچیدگی و بهبود ساختار داده",
                            "نکته کلیدی: رعایت پیش‌نیازهای تحلیل در مثال‌های عملی",
                        ],
                        "example": "برای مثال، در یک آرایه مرتب می‌توان با مقایسه میانی نیمی از فضا را حذف کرد.",
                        "code_or_formula": "T(n) = O(log n)",
                    }
                ],
                "comparisons": [
                    {"topic": "روش اول در برابر روش دوم", "items": ["روش اول سریع‌تر است.", "روش دوم ساده‌تر است."]}
                ],
                "key_takeaways": ["پیش‌شرط اصلی الگوریتم، مرتب بودن ورودی است."],
                "technical_terms": [{"term": "Lecture", "fa": "جلسه درسی", "note": "نمونه آزمایشی"}],
            }
        elif sname == "ExamPointsOutput":
            data = {
                "title_fa": "نکات امتحانی جلسه",
                "high_yield_topics": ["مبحث اصلی اول"],
                "high_yield_questions": [
                    {"question": "تعریف اصلی این جلسه چیست؟", "answer_hint": "مرور مقدمه", "timestamp": "00:00:00"}
                ],
                "formulas_or_definitions": ["تعریف پایه"],
            }
        elif sname == "SIDigestOutput":
            data = {
                "title_fa": "جزوه فشرده SI",
                "core_idea_fa": "ایده مرکزی این جلسه به صورت خلاصه.",
                "prerequisites": ["آشنایی با مفاهیم پایه"],
                "worked_steps": [{"timestamp": "00:00:00", "heading": "گام اول", "bullets": ["توضیح گام اول"]}],
                "common_pitfalls": ["اشتباه رایج دانشجویان"],
                "self_check": ["آیا می‌توانید مفهوم اصلی را با مثال توضیح دهید؟"],
            }
        elif sname == "TranslationChunkOutput":
            data = {
                "paragraphs": [{"start_sec": 0.0, "end_sec": 10.0, "text_fa": "ترجمه فارسی آزمایشی پاراگراف."}]
            }
        elif sname == "ChunkDigestOutput":
            data = {
                "summary_fa": "تحلیل فشرده بخش آزمایشی.",
                "concepts": ["مفهوم محوری بخش و رابطه علت‌ومعلولی"],
                "key_points": ["نکته کلیدی: توضیح تحلیلی بخش"],
                "examples_or_commands": ["مثال کاربردی بخش"],
                "comparisons": ["مقایسه دو رویکرد اصلی"],
                "exam_hints": ["نکته امتحانی بخش"],
                "technical_terms": [],
            }
        elif sname == "QuizOutput":
            data = {
                "title_fa": "آزمون جلسه آزمایشی",
                "questions": [
                    {
                        "question": f"سوال آزمایشی شماره {i + 1} درباره مفهوم کلیدی این جلسه چیست؟",
                        "options": ["گزینه اول", "گزینه دوم", "گزینه سوم", "گزینه چهارم"],
                        "correct_option_id": i % 4,
                        "explanation": "توضیح کوتاه آزمایشی بر اساس متن جلسه.",
                    }
                    for i in range(5)
                ],
            }
        elif sname == "CheatSheetOutput":
            data = {
                "title_fa": "تقلب‌نامه شب امتحان",
                "key_definitions": ["تعریف کلیدی اول: توضیح فشرده."],
                "formulas": ["f(x) = ax + b"],
                "exam_traps": ["دام امتحانی: اشتباه گرفتن دو مفهوم مشابه."],
                "comparisons": [
                    {"topic": "روش الف در برابر روش ب", "points": ["روش الف سریع‌تر است.", "روش ب دقیق‌تر است."]}
                ],
            }
        elif sname == "LectureAnswerOutput":
            data = {
                "answer_fa": "پاسخ آزمایشی بر اساس متن همین جلسه آموزشی.",
                "covered_in_lecture": True,
                "related_timestamps": ["00:00:00"],
            }
        elif sname == "AnkiDeckOutput":
            data = {
                "title_fa": "فلش‌کارت‌های جلسه آزمایشی",
                "cards": [
                    {
                        "front": f"مفهوم کلیدی شماره {i + 1} این جلسه چیست؟",
                        "back": f"توضیح فشرده مفهوم شماره {i + 1} بر اساس متن کلاس.",
                        "tags": ["lectra", "exam_review"],
                    }
                    for i in range(10)
                ],
            }
        else:
            data = json.loads("{}")
        return schema.model_validate(data), LLMUsage(input_tokens=10, output_tokens=20, latency_ms=1)
