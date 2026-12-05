"""LLM 抽象层：mock（离线确定性）与 OpenAI 兼容 HTTP 两种后端。

与 embeddings 同样的取舍：业务代码只面对 ``LLMClient``，换 vLLM / Ollama / 云 API
只改 ``LLM_BASE_URL`` 与 ``LLM_PROVIDER``。设计文档 6.5 的四道校验都在上层做，
这里只负责"拿到一段文本 + 用量 + 耗时"，以及把解析失败明确区分为「模型输出非法」。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import httpx

from app.core.config import get_settings

# 模型把 JSON 包在 ```json ... ``` 里是常见现象，解析前先剥壳
_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)
# mock 后端从 prompt 里捞证据 id，保证"证据可追溯"链路在离线下也能被断言
_EVIDENCE_ID = re.compile(r"ev-[0-9a-f]{6,}")


class LLMError(RuntimeError):
    """调用侧失败（网络、超时、非 2xx、重试耗尽）。"""


class InvalidOutput(LLMError):
    """模型返回了非 JSON 或缺少必需字段。"""


@dataclass(slots=True)
class LLMResult:
    text: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    def json(self) -> dict[str, Any]:
        """解析为 dict；失败抛 ``InvalidOutput``（由上层决定重试还是降级）。"""
        body = _FENCE.sub(r"\1", self.text)
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise InvalidOutput(f"model output is not valid JSON: {exc}: {self.text[:200]!r}") from exc
        if not isinstance(data, dict):
            raise InvalidOutput(f"model output must be a JSON object, got {type(data).__name__}")
        return data


@runtime_checkable
class LLMClient(Protocol):
    model: str

    async def complete(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool = True,
        temperature: float = 0.1,
    ) -> LLMResult:
        """一次补全请求。实现方负责并发上限与超时。"""


class MockLLMClient:
    """离线 mock：从 prompt 里提取证据 id，返回结构合法的诊断 JSON。

    刻意保持确定性（同输入同输出），评测断言才能稳定；同时也说明它不产生
    语义推理——任何"mock 通过了评测"的说法都只代表链路通了。
    """

    def __init__(self, model: str = "mock-llm") -> None:
        self.model = model

    def _pick(self, user: str, options: list[str]) -> str:
        digest = hashlib.sha256(user.encode("utf-8")).digest()
        return options[digest[0] % len(options)]

    async def complete(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool = True,
        temperature: float = 0.1,
    ) -> LLMResult:
        evidence_ids = list(dict.fromkeys(_EVIDENCE_ID.findall(user)))
        root_cause = self._pick(
            user,
            [
                "磁盘写入失败导致服务不可用（mock 推断）",
                "依赖下游超时引发级联失败（mock 推断）",
                "资源配额不足触发限流（mock 推断）",
            ],
        )
        payload = {
            "root_cause": root_cause,
            "confidence": 0.6,
            "evidence": evidence_ids or ["ev-mock-000000"],
            "actions": [
                {
                    "tool": "noop",
                    "target": "mock-target",
                    "params": {"reason": "mock backend: 链路验证用，不产生真实变更"},
                }
            ],
        }
        text = json.dumps(payload, ensure_ascii=False)
        return LLMResult(
            text=text,
            model=self.model,
            prompt_tokens=max(1, (len(system) + len(user)) // 4),
            completion_tokens=max(1, len(text) // 4),
            latency_ms=0,
            raw={"mock": True},
        )


class OpenAICompatClient:
    """OpenAI 兼容 ``/chat/completions``：vLLM、Ollama(/v1)、云 API 都适用。"""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "EMPTY",
        timeout_s: float = 30.0,
        max_concurrency: int = 8,
        max_retries: int = 2,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._sem = asyncio.Semaphore(max(1, max_concurrency))

    async def _one(self, payload: dict) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                    resp = await client.post(
                        f"{self.base_url}/chat/completions", json=payload, headers=headers
                    )
                if resp.status_code >= 500:
                    raise LLMError(f"upstream {resp.status_code}: {resp.text[:200]}")
                resp.raise_for_status()
                return resp.json()
            except (httpx.HTTPError, LLMError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
        raise LLMError(f"llm call failed after {self.max_retries + 1} attempts: {last_exc}") from last_exc

    async def complete(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool = True,
        temperature: float = 0.1,
    ) -> LLMResult:
        cfg = get_settings()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": int(getattr(cfg, "llm_max_tokens", 2048)),
        }
        if json_mode:
            # vLLM 与 Ollama /v1 都支持 response_format；不支持的服务会忽略该字段
            payload["response_format"] = {"type": "json_object"}

        started = time.perf_counter()
        async with self._sem:
            data = await self._one(payload)
        latency_ms = int((time.perf_counter() - started) * 1000)

        try:
            choice = data["choices"][0]
            text = choice["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected response shape: {json.dumps(data)[:300]}") from exc
        usage = data.get("usage") or {}
        if not text.strip():
            # 推理模型可能把 max_tokens 全花在 reasoning 上，content 为空；
            # 明确报错（由上层重试/降级），而不是当成"模型给了空答案"
            raise LLMError(
                "模型返回空 content：可能 reasoning_tokens 占满 max_tokens"
                f"（completion={usage.get('completion_tokens')}），请调大 LLM_MAX_TOKENS"
            )
        return LLMResult(
            text=text,
            model=data.get("model") or self.model,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=latency_ms,
            raw=data,
        )


def build_llm() -> LLMClient:
    """按配置装配 LLM 后端。

    - ``deepseek``：官方 API（``https://api.deepseek.com/v1``），key 从 ``DEEPSEEK_API_KEY`` 读；
      没有 key 直接抛错，避免"以为是真模型、其实在跑 mock"。
    - ``openai``：任意 OpenAI 兼容端点（vLLM / Ollama /v1 / 其他云）。
    - ``mock``：只用于单测，命令行与评测默认不使用。
    """
    cfg = get_settings()
    if cfg.llm_provider == "mock":
        return MockLLMClient()
    if cfg.llm_provider == "deepseek":
        key = (cfg.deepseek_api_key or cfg.llm_api_key or os.environ.get("DEEPSEEK_API_KEY", "")).strip()
        if not key:
            raise LLMError("缺少 DeepSeek API key：请设置环境变量 DEEPSEEK_API_KEY（或 LLM_API_KEY）后再运行")
        return OpenAICompatClient(
            base_url=cfg.llm_base_url or "https://api.deepseek.com/v1",
            model=cfg.llm_model,
            api_key=key,
            timeout_s=cfg.llm_timeout_s,
            max_concurrency=cfg.llm_max_concurrency,
        )
    if cfg.llm_provider == "openai":
        return OpenAICompatClient(
            base_url=cfg.llm_base_url,
            model=cfg.llm_model,
            api_key=cfg.llm_api_key,
            timeout_s=cfg.llm_timeout_s,
            max_concurrency=cfg.llm_max_concurrency,
        )
    raise LLMError(f"unknown llm provider: {cfg.llm_provider}")
