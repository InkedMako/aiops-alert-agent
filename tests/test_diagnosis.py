"""诊断四道校验测试（注入假模型，不联网）。

覆盖：证据可追溯、证据数量下限、置信度范围、动作白名单、风险重算优先于模型自报。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.services.diagnosis import (
    DiagnosisError,
    _validate,
    diagnose,
)
from app.services.llm import InvalidOutput, LLMResult
from app.services.telemetry import Evidence


def _evidence() -> list[Evidence]:
    return [
        Evidence(id="ev-aaaa1111", source="metrics", service="order-api", summary="disk 72→96"),
        Evidence(id="ev-bbbb2222", source="logs", service="order-api", summary="app.log 12GB"),
        Evidence(id="ev-cccc3333", source="changes", service="order-api", summary="no change"),
    ]


def _payload(**overrides):
    base = {
        "root_cause": "日志未轮转导致磁盘堆积",
        "confidence": 0.7,
        "evidence": ["ev-aaaa1111", "ev-bbbb2222"],
        "actions": [{"tool": "cleanup_logs", "target": "order-api", "params": {"keep_last": 3}}],
    }
    base.update(overrides)
    return base


class FakeLLM:
    def __init__(self, *payloads):
        self.payloads = list(payloads)
        self.calls = 0

    async def complete(self, system, user, *, json_mode=True, temperature=0.1):
        self.calls += 1
        payload = self.payloads[min(self.calls - 1, len(self.payloads) - 1)]
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return LLMResult(
            text=text,
            model="fake-model",
            prompt_tokens=100,
            completion_tokens=20,
            latency_ms=5,
            raw={},
        )


def _settings(max_attempts=2, provider="deepseek"):
    return SimpleNamespace(llm_max_attempts=max_attempts, llm_provider=provider)


def test_validate_accepts_good_payload():
    result = _validate(_payload(), _evidence())
    assert result.root_cause.startswith("日志未轮转")
    assert result.risk_level == "low"
    assert result.evidence_ids == ["ev-aaaa1111", "ev-bbbb2222"]


def test_validate_rejects_fabricated_evidence():
    with pytest.raises(InvalidOutput, match="不存在的证据"):
        _validate(_payload(evidence=["ev-aaaa1111", "ev-deadbeef"]), _evidence())


def test_validate_requires_two_evidence():
    with pytest.raises(InvalidOutput, match="证据不足"):
        _validate(_payload(evidence=["ev-aaaa1111"]), _evidence())


def test_validate_rejects_out_of_range_confidence():
    with pytest.raises(InvalidOutput, match="confidence"):
        _validate(_payload(confidence=1.7), _evidence())


def test_validate_rejects_unknown_tool():
    with pytest.raises(InvalidOutput, match="白名单"):
        _validate(_payload(actions=[{"tool": "rm_rf", "target": "x"}]), _evidence())


def test_validate_recomputes_risk_and_notes_mismatch():
    result = _validate(
        _payload(risk_level="low", actions=[{"tool": "restart_pod", "target": "order-api"}]),
        _evidence(),
    )
    assert result.risk_level == "high", "重启必须按工具表算 high，不采信模型自报"
    assert any("不一致" in note or "不合法" in note for note in result.notes)


@pytest.mark.asyncio
async def test_diagnose_happy_path(monkeypatch):
    monkeypatch.setattr("app.services.diagnosis.get_settings", lambda: _settings())
    fake = FakeLLM(_payload())
    result = await diagnose(
        title="order-api: DiskUsageHigh",
        service="order-api",
        severity="critical",
        alertnames=["DiskUsageHigh"],
        evidence=_evidence(),
        llm=fake,
    )
    assert fake.calls == 1
    assert result.model == "fake-model"
    assert result.provider == "deepseek"
    assert result.attempts == 1


@pytest.mark.asyncio
async def test_diagnose_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr("app.services.diagnosis.get_settings", lambda: _settings(max_attempts=2))
    fake = FakeLLM(_payload(evidence=["ev-deadbeef", "ev-bbbb2222"]), _payload())
    result = await diagnose(
        title="t",
        service="order-api",
        severity="critical",
        alertnames=["DiskUsageHigh"],
        evidence=_evidence(),
        llm=fake,
    )
    assert fake.calls == 2
    assert result.attempts == 2


@pytest.mark.asyncio
async def test_diagnose_gives_up_after_max_attempts(monkeypatch):
    monkeypatch.setattr("app.services.diagnosis.get_settings", lambda: _settings(max_attempts=2))
    fake = FakeLLM({"root_cause": "", "confidence": 0.5, "evidence": [], "actions": []})
    with pytest.raises(DiagnosisError):
        await diagnose(
            title="t",
            service="order-api",
            severity="critical",
            alertnames=["DiskUsageHigh"],
            evidence=_evidence(),
            llm=fake,
        )
    assert fake.calls == 2


@pytest.mark.asyncio
async def test_diagnose_refuses_without_evidence(monkeypatch):
    monkeypatch.setattr("app.services.diagnosis.get_settings", lambda: _settings())
    fake = FakeLLM(_payload())
    with pytest.raises(DiagnosisError, match="没有取到任何证据"):
        await diagnose(
            title="t",
            service="unknown-svc",
            severity="critical",
            alertnames=["X"],
            evidence=[],
            llm=fake,
        )
    assert fake.calls == 0
