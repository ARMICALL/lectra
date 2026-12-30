"""Unit tests for the AvalAI OpenAI-compatible LLM provider and router integration."""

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


def test_avalai_omitted_when_key_empty():
    settings = Settings(
        _env_file=None,
        avalai_api_key="   ",
        groq_api_key="groq-test-key",
        llm_provider_order="avalai,groq",
    )
    providers = build_providers_from_settings(settings)
    assert [p.name for p in providers] == ["groq"]


def test_avalai_initialized_with_defaults_order_and_bypasses_proxy(monkeypatch):
    monkeypatch.setenv("AVALAI_API_KEY", "aa-secret-token")
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret-token")
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "avalai,freemodel,groq,gemini")
    monkeypatch.setenv("OUTBOUND_PROXY_URL", "http://proxy:8080")
    monkeypatch.setenv("OUTBOUND_PROXY_DOMAINS", "api.avalai.ir,api.groq.com")
    monkeypatch.delenv("AVALAI_BASE_URL", raising=False)
    monkeypatch.delenv("AVALAI_MODEL", raising=False)
    monkeypatch.delenv("AVALAI_USE_PROXY", raising=False)

    settings = Settings(_env_file=None)
    assert settings.avalai_base_url == "https://api.avalai.ir/v1"
    assert settings.avalai_model == "gpt-5.4-mini"
    assert settings.avalai_use_proxy is False

    providers = build_providers_from_settings(settings)
    assert [p.name for p in providers] == ["avalai", "groq"]

    av = providers[0]
    assert isinstance(av, OpenAICompatibleProvider)
    assert av.base_url == "https://api.avalai.ir/v1"
    assert av.model_id == "gpt-5.4-mini"
    assert av.proxy_url == ""
    assert providers[1].proxy_url == "http://proxy:8080"


def test_avalai_uses_proxy_only_when_explicitly_enabled():
    settings = Settings(
        _env_file=None,
        avalai_api_key="aa-key",
        avalai_use_proxy=True,
        outbound_proxy_url="http://proxy:8080",
        outbound_proxy_domains="api.groq.com",
        llm_provider_order="avalai",
    )
    providers = build_providers_from_settings(settings)
    assert len(providers) == 1
    assert providers[0].proxy_url == "http://proxy:8080"


def test_avalai_custom_base_url_model_and_default_order():
    settings = Settings(
        _env_file=None,
        gemini_api_key="g-key",
        avalai_api_key="aa-key",
        avalai_base_url="https://custom.avalai.ir/v1/",
        avalai_model="gpt-5.4-mini-custom",
        freemodel_in_api_key="fm-key",
        groq_api_key="q-key",
    )
    providers = build_providers_from_settings(settings)
    assert [p.name for p in providers] == ["groq", "gemini", "freemodel", "avalai"]
    av = providers[3]
    assert isinstance(av, OpenAICompatibleProvider)
    assert av.base_url == "https://custom.avalai.ir/v1"
    assert av.model_id == "gpt-5.4-mini-custom"


def test_avalai_uses_large_chunk_target():
    av = OpenAICompatibleProvider(
        name="avalai",
        base_url="https://api.avalai.ir/v1",
        api_key="aa-key",
        model_id="gpt-5.4-mini",
    )
    router = LLMRouter([av], chunk_target_tokens=16000, fallback_chunk_target_tokens=2000)
    assert router._effective_chunk_target(av) == 16000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (401, LLMProviderError),
        (402, LLMProviderError),
        (403, LLMProviderError),
        (429, LLMRateLimitError),
        (500, LLMProviderError),
    ],
)
async def test_avalai_http_errors_direct_and_never_leak_key(
    monkeypatch, caplog, status_code, expected_exc
):
    secret = "aa-super-secret-key-123456"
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
            return httpx.Response(status_code, json={"error": "failed"}, headers={"Retry-After": "12"})

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    provider = OpenAICompatibleProvider(
        name="avalai",
        base_url="https://api.avalai.ir/v1",
        api_key=secret,
        model_id="gpt-5.4-mini",
        proxy_url="",
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(expected_exc) as exc_info:
        await provider.generate_json("sys", "usr", KeyPointsOutput)

    assert captured["url"] == "https://api.avalai.ir/v1/chat/completions"
    assert captured["auth"] == f"Bearer {secret}"
    assert captured["model"] == "gpt-5.4-mini"
    assert "proxy" not in captured["client_kwargs"]
    assert secret not in str(exc_info.value)
    assert secret not in caplog.text
    assert exc_info.value.status_code == status_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail_exc", "expect_cooldown"),
    [
        (LLMProviderError("avalai returned HTTP 401", status_code=401), True),
        (LLMProviderError("avalai returned HTTP 402", status_code=402), True),
        (LLMProviderError("avalai returned HTTP 403", status_code=403), True),
        (LLMRateLimitError("avalai rate limited", retry_after_sec=30.0), True),
        (LLMProviderError("avalai returned HTTP 500", status_code=500), False),
    ],
)
async def test_avalai_failover_and_cooldown(caplog, fail_exc, expect_cooldown):
    now = [100.0]
    av = _StubProvider("avalai", fail_exc=fail_exc)
    groq = _StubProvider("groq")
    router = LLMRouter([av, groq], max_retries=2, cooldown_sec=60.0, clock=lambda: now[0])

    with caplog.at_level(logging.WARNING):
        res1, meta1 = await router.generate_json("sys", "usr", KeyPointsOutput)
    assert res1.title_fa == "عنوان تست"
    assert meta1.provider == "groq"
    assert av.calls == 1
    assert groq.calls == 1
    assert router._is_on_cooldown("avalai") is expect_cooldown

    _res2, meta2 = await router.generate_json("sys", "usr", KeyPointsOutput)
    assert meta2.provider == "groq"
    if expect_cooldown:
        assert av.calls == 1
    else:
        assert av.calls == 2
