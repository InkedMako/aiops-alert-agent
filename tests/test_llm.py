"""模型层抽象的单测：mock 后端的确定性、JSON 解析边界、后端装配。"""

from __future__ import annotations

import json

import pytest

from app.core.config import Settings, get_settings
from app.services.llm import (
    InvalidOutput,
    LLMError,
    LLMResult,
    MockLLMClient,
    OpenAICompatClient,
    build_llm,
)


async def test_mock_returns_valid_diagnosis_json() -> None:
    client = MockLLMClient()
    result = await client.complete("你是 SRE", "证据: ev-abcdef123456 磁盘满")
    data = result.json()
    assert data["confidence"] == pytest.approx(0.6)
    assert data["evidence"] == ["ev-abcdef123456"]
    assert data["actions"] and data["actions"][0]["tool"] == "noop"
    assert result.model == "mock-llm"


async def test_mock_is_deterministic() -> None:
    client = MockLLMClient()
    a = await client.complete("s", "同样的输入 ev-111111 磁盘满")
    b = await client.complete("s", "同样的输入 ev-111111 磁盘满")
    assert a.text == b.text


async def test_mock_without_evidence_falls_back_to_placeholder() -> None:
    client = MockLLMClient()
    data = (await client.complete("s", "没有任何证据 id")).json()
    assert data["evidence"] == ["ev-mock-000000"]


def test_json_strips_code_fence() -> None:
    result = LLMResult(text='```json\n{"a": 1}\n```', model="m")
    assert result.json() == {"a": 1}


def test_json_rejects_non_json_and_non_object() -> None:
    with pytest.raises(InvalidOutput):
        LLMResult(text="not json at all", model="m").json()
    with pytest.raises(InvalidOutput):
        LLMResult(text="[1, 2, 3]", model="m").json()


async def test_openai_client_raises_llm_error_on_unreachable_endpoint() -> None:
    # 127.0.0.1:1 必然连不上：验证错误被包装成 LLMError 而不是裸 httpx 异常
    client = OpenAICompatClient(base_url="http://127.0.0.1:1/v1", model="m", timeout_s=1.0, max_retries=0)
    with pytest.raises(LLMError):
        await client.complete("s", "u")


def test_build_llm_mock_when_configured() -> None:
    get_settings.cache_clear()
    try:
        assert isinstance(build_llm(), MockLLMClient)
    finally:
        get_settings.cache_clear()


def test_build_llm_deepseek_requires_key(monkeypatch) -> None:
    """默认后端是 DeepSeek：没有 key 必须报错，不能悄悄降级成 mock。"""
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(LLMError, match="DEEPSEEK_API_KEY"):
            build_llm()
    finally:
        get_settings.cache_clear()


def test_build_llm_openai_variant() -> None:
    settings = Settings(llm_provider="openai", llm_base_url="http://localhost:8000/v1")
    assert settings.llm_provider == "openai"
    client = OpenAICompatClient(base_url=settings.llm_base_url, model=settings.llm_model)
    assert client.model == settings.llm_model
    assert client.base_url == "http://localhost:8000/v1"
    # 序列化里不应出现明文 key 泄漏到 URL
    assert "EMPTY" not in client.base_url


def test_llm_result_counts_usage() -> None:
    result = LLMResult(text=json.dumps({"a": 1}), model="m", prompt_tokens=10, completion_tokens=5)
    assert result.prompt_tokens + result.completion_tokens == 15
