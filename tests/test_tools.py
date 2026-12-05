"""工具网关：契约、超时、重试策略、失败注入。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.services import tools


async def test_query_metrics_returns_contract(db_required_unused=None):
    result = await tools.call("query_metrics", service="order-api")
    assert result.ok is True
    assert "metrics" in result.data
    assert result.data["metrics"]
    assert result.trace_id
    assert isinstance(result.latency_ms, int)
    assert result.attempts == 1


async def test_unknown_service_is_read_error_with_one_retry():
    result = await tools.call("query_metrics", service="no-such-service-xyz")
    assert result.ok is False
    assert result.error and result.error["code"] == "not_found"
    assert result.attempts == 2, "读类工具应该重试 1 次"


async def test_execute_action_is_never_retried(monkeypatch):
    calls = {"n": 0}

    async def boom(**kwargs):
        calls["n"] += 1
        raise tools.ToolError("exec_failed", "mock 失败")

    monkeypatch.setitem(tools._IMPLS, "execute_action", boom)
    result = await tools.call("execute_action", action="restart_service", target="db-01", params={})
    assert result.ok is False
    assert result.error["code"] == "exec_failed"
    assert result.attempts == 1, "执行类工具重试会放大副作用"
    assert calls["n"] == 1


async def test_timeout_is_reported(monkeypatch):
    async def slow(**kwargs):
        await asyncio.sleep(0.2)
        return {}

    monkeypatch.setitem(tools._IMPLS, "query_metrics", slow)
    monkeypatch.setattr(tools, "get_settings", lambda: SimpleNamespace(tool_timeout_read_s=0.05))
    result = await tools.call("query_metrics", service="order-api")
    assert result.ok is False
    assert result.error["code"] == "timeout"
    assert result.attempts == 2


async def test_execute_failure_injection(monkeypatch):
    fake = SimpleNamespace(mock_exec_delay_ms=0, mock_exec_failure_rate=1.0, mock_rollback_failure_rate=0.0)
    monkeypatch.setattr(tools, "get_settings", lambda: fake)
    result = await tools.call("execute_action", action="cleanup_logs", target="db-01", params={})
    assert result.ok is False
    assert result.error["code"] == "exec_failed"


async def test_deterministic_failure_injection(monkeypatch):
    """MOCK_FAIL_ACTIONS 能精确指定失败步骤，不用靠随机率碰运气。"""
    fake = SimpleNamespace(
        mock_exec_delay_ms=0,
        mock_exec_failure_rate=0.0,
        mock_rollback_failure_rate=0.0,
        mock_fail_actions="clear_disk",
    )
    monkeypatch.setattr(tools, "get_settings", lambda: fake)

    ok = await tools.call("execute_action", action="scale_out", target="api-01", params={})
    bad = await tools.call("execute_action", action="clear_disk", target="db-01", params={})
    rollback_ok = await tools.call(
        "execute_action", action="rollback:scale_in", target="api-01", params={}
    )

    assert ok.ok is True
    assert bad.ok is False and bad.error["code"] == "injected_failure"
    assert rollback_ok.ok is True, "没在名单里的回滚动作应正常执行"


async def test_execute_succeeds_when_rate_zero(monkeypatch):
    fake = SimpleNamespace(mock_exec_delay_ms=0, mock_exec_failure_rate=0.0, mock_rollback_failure_rate=0.0)
    monkeypatch.setattr(tools, "get_settings", lambda: fake)
    result = await tools.call("execute_action", action="scale_out", target="api-01", params={"replicas": 3})
    assert result.ok is True
    assert result.data["applied"] is True


async def test_unknown_tool_raises():
    try:
        await tools.call("drop_database", target="x")
    except tools.ToolError as exc:
        assert exc.code == "unknown_tool"
    else:  # pragma: no cover
        raise AssertionError("未知工具必须拒绝")
