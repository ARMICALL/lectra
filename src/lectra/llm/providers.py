"""LLM provider implementations: Gemini (google-genai >=3.8), OpenAI-compatible, and Mock."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Protocol, TypeVar

import httpx
from pydantic import BaseModel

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


_STATUS_CODE_RE = re.compile(r"\b(408|429|500|502|503|504|529)\b")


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
    """Uses modern google-genai >= 3.8 Interactions API (store=False, zero tools)."""

    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model_id: str = "gemini-helium",
        timeout_sec: float = 90.0,
        proxy_url: str = "",
        sdk_attempts: int = 1,
    ) -> None:
        self.api_key = api_key
        self.model_id = model_id
        self.timeout_sec = timeout_sec
        self.proxy_url = proxy_url
        # Disable google-genai's hidden 5-attempt / 60s exponential backoff; LLMRouter owns retries.
        self.sdk_attempts = max(1, sdk_attempts)
        self._client = None

    def _get_client(self):
        if self._client is None:
            from google import genai

            http_options: dict = {
                "timeout": int(self.timeout_sec * 1000),
                "retry_options": {"attempts": self.sdk_attempts},
            }
            if self.proxy_url:
                http_options["async_client_args"] = {"proxy": self.proxy_url}
            self._client = genai.Client(api_key=self.api_key, http_options=http_options)
        return self._client

    async def generate_json(
        self, system_prompt: str, user_prompt: str, schema: type[T]
    ) -> tuple[T, LLMUsage]:
        t0 = time.monotonic()
        client = self._get_client()
        try:
            interaction = await client.aio.interactions.create(
                model=self.model_id,
                system_instruction=system_prompt,
                input=user_prompt,
                store=False,
                timeout=self.timeout_sec,
            )
        except Exception as exc:
            status_code = _extract_status_code(exc)
            msg = str(exc)
            low = msg.lower()
            if status_code == 429 or "429" in msg or "resource_exhausted" in low or "rate limit" in low:
                raise LLMRateLimitError("Gemini rate limited (429)") from exc
            if status_code is not None:
                raise LLMProviderError(
                    f"Gemini request failed (HTTP {status_code}: {type(exc).__name__})",
                    status_code=status_code,
                ) from exc
            raise LLMProviderError(f"Gemini request failed: {type(exc).__name__}") from exc

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        text = interaction.output_text or ""
        try:
            parsed = schema.model_validate_json(_extract_json_text(text))
        except Exception as exc:
            raise LLMProviderError(f"Gemini invalid JSON output: {exc}") from exc

        usage_obj = getattr(interaction, "usage", None)
        in_tok = int(getattr(usage_obj, "total_input_tokens", 0) or 0) if usage_obj else 0
        out_tok = int(getattr(usage_obj, "total_output_tokens", 0) or 0) if usage_obj else 0
        return parsed, LLMUsage(input_tokens=in_tok, output_tokens=out_tok, latency_ms=elapsed_ms)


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
        client_kwargs: dict = {"timeout": self.timeout_sec}
        if self.proxy_url:
            client_kwargs["proxy"] = self.proxy_url
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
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
