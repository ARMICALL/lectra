"""Unit tests for the FreeModel OpenAI-compatible LLM provider and router integration."""

from __future__ import annotations

import logging

import httpx
import pytest

from lectra.config import Settings
from lectra.llm.providers import (
    LLMProviderError,
    LLMRateLimitError,
    LLMUsage,
    OpenAICompatibleProvider,
)
from lectra.llm.router import LLMRouter, build_providers_from_settings
from lectra.llm.schemas import KeyPointsOutput


class _StubProvider:
    def __init__(self, name: str, fail_exc: Exception | None = None) -> None:
        self.name = name
        self.model_id = f"{name}-model"
        self.fail_exc = fail_exc
        self.calls = 0

    async def generate_json(self, system_prompt, user_prompt, schema):
        self.calls += 1
        if self.fail_exc is not None:
            raise self.fail_exc
        return (
            schema(
                title_fa="عنوان تست",
                executive_summary_fa="خلاصه تست",
                sections=[],
                technical_terms=[],
            ),
            LLMUsage(input_tokens=10, output_tokens=20, latency_ms=1),
        )


def test_freemodel_omitted_when_key_empty():
    settings = Settings(
        _env_file=None,
        freemodel_in_api_key="   ",
        groq_api_key="groq-test-key",
        llm_provider_order="freemodel,groq",
    )
    providers = build_providers_from_settings(settings)
    assert [p.name for p in providers] == ["groq"]


def test_freemodel_initialized_with_defaults_order_and_proxy(monkeypatch):
    monkeypatch.setenv("FREEMODEL_IN_API_KEY", "fm-secret-token")
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret-token")
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "freemodel,groq,gemini")
    monkeypatch.setenv("OUTBOUND_PROXY_URL", "http://proxy:8080")
    monkeypatch.delenv("FREEMODEL_BASE_URL", raising=False)
    monkeypatch.delenv("FREEMODEL_MODEL", raising=False)

    settings = Settings(_env_file=None)
    assert settings.freemodel_base_url == "https://freemodel.in/v1"
    assert settings.freemodel_model == "deepseek-v4.1-flash-1017"
    assert "freemodel.in" in settings.outbound_proxy_domain_tuple

    providers = build_providers_from_settings(settings)
    assert [p.name for p in providers] == ["freemodel", "groq"]

    fm = providers[0]
    assert isinstance(fm, OpenAICompatibleProvider)
    assert fm.base_url == "https://freemodel.in/v1"
    assert fm.model_id == "deepseek-v4.1-flash-1017"
    assert fm.proxy_url == "http://proxy:8080"


def test_freemodel_custom_base_url_and_model_in_default_order():
    settings = Settings(
        _env_file=None,
        gemini_api_key="g-key",
        freemodel_in_api_key="fm-key",
        freemodel_base_url="https://custom.freemodel.example/v1/",
        freemodel_model="custom-model",
        groq_api_key="q-key",
    )
    providers = build_providers_from_settings(settings)
    assert [p.name for p in providers] == ["gemini", "freemodel", "groq"]
    fm = providers[1]
    assert isinstance(fm, OpenAICompatibleProvider)
    assert fm.base_url == "https://custom.freemodel.example/v1"
    assert fm.model_id == "custom-model"


def test_freemodel_chunk_target_and_concurrency_cap():
    fm = OpenAICompatibleProvider(
        name="freemodel",
        base_url="https://freemodel.in/v1",
        api_key="fm-key",
        model_id="deepseek-v4.1-flash-1017",
    )
    router_high = LLMRouter([fm], max_concurrency=8, chunk_target_tokens=16000)
    assert 12000 <= router_high._effective_chunk_target(fm) <= 16000
    assert router_high._effective_concurrency([fm]) == 3

    router_low = LLMRouter([fm], max_concurrency=2, chunk_target_tokens=14000)
    assert router_low._effective_chunk_target(fm) == 14000
    assert router_low._effective_concurrency([fm]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (402, LLMProviderError),
        (403, LLMProviderError),
        (429, LLMRateLimitError),
    ],
)
async def test_freemodel_http_errors_never_leak_key(monkeypatch, caplog, status_code, expected_exc):
    secret = "fm-super-secret-key-987654"
    captured: dict = {}

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, *, headers, json):
            captured["url"] = url
            captured["auth"] = headers.get("Authorization")
            captured["model"] = json.get("model")
            return httpx.Response(status_code, json={"error": "denied"}, headers={"Retry-After": "15"})

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    provider = OpenAICompatibleProvider(
        name="freemodel",
        base_url="https://freemodel.in/v1",
        api_key=secret,
        model_id="deepseek-v4.1-flash-1017",
        proxy_url="http://proxy:8080",
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(expected_exc) as exc_info:
        await provider.generate_json("sys", "usr", KeyPointsOutput)

    assert captured["url"] == "https://freemodel.in/v1/chat/completions"
    assert captured["auth"] == f"Bearer {secret}"
    assert captured["model"] == "deepseek-v4.1-flash-1017"
    assert captured["client_kwargs"]["proxy"] == "http://proxy:8080"
    assert secret not in str(exc_info.value)
    assert secret not in caplog.text
    if status_code in (402, 403):
        assert exc_info.value.status_code == status_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fail_exc",
    [
        LLMProviderError("freemodel returned HTTP 402", status_code=402),
        LLMProviderError("freemodel returned HTTP 403", status_code=403),
        LLMRateLimitError("freemodel rate limited", retry_after_sec=30.0),
    ],
)
async def test_freemodel_failover_and_cooldown_on_402_403_429(caplog, fail_exc):
    now = [100.0]
    fm = _StubProvider("freemodel", fail_exc=fail_exc)
    groq = _StubProvider("groq")
    router = LLMRouter([fm, groq], max_retries=2, cooldown_sec=60.0, clock=lambda: now[0])

    with caplog.at_level(logging.WARNING):
        res1, meta1 = await router.generate_json("sys", "usr", KeyPointsOutput)
    assert res1.title_fa == "عنوان تست"
    assert meta1.provider == "groq"
    assert fm.calls == 1
    assert groq.calls == 1
    assert router._is_on_cooldown("freemodel")

    # Subsequent call skips cooled-down freemodel immediately.
    _res2, meta2 = await router.generate_json("sys", "usr", KeyPointsOutput)
    assert meta2.provider == "groq"
    assert fm.calls == 1
    assert groq.calls == 2
