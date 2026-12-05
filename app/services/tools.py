"""工具网关（设计文档 6.4）：统一契约、超时、重试策略、失败注入。

为什么要有这一层，而不是到处直接读文件：
- **契约统一**：每个工具都返回 `{ok, data, error, trace_id, latency_ms}`，调用方不用记各家的形状；
- **超时**：读类 3s、检索类 2s、执行类 30s、验证类 5s，超时即失败，不无限等；
- **重试策略**：只对读类做 1 次重试；**执行类绝不重试**（可能已经产生副作用）；
- **失败注入**：mock 层可以按比例失败，否则"回滚成功率"这种指标根本测不出来；
- **可观测**：每次调用都打日志；执行/验证类同时写审计。

真实环境里把 `_query_metrics` 等函数换成 Prometheus / Loki / CMDB 的客户端即可，
上层（取证、执行器）一行不用改。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.metrics import TOOL_CALLS, TOOL_LATENCY
from app.core.trace import current_trace_id

log = get_logger("app.services.tools")

SCENARIO_DIR = Path(__file__).resolve().parents[2] / "scenarios"


class ToolError(RuntimeError):
    """工具实现主动报错（业务失败，不是超时）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(slots=True)
class ToolResult:
    """统一契约。"""

    ok: bool
    tool: str
    data: dict[str, Any] = field(default_factory=dict)
    error: dict[str, str] | None = None
    trace_id: str = ""
    latency_ms: int = 0
    attempts: int = 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "data": self.data,
            "error": self.error,
            "trace_id": self.trace_id,
            "latency_ms": self.latency_ms,
            "tool": self.tool,
        }


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    kind: str  # read / search / exec / verify
    timeout_attr: str
    retries: int = 0


TOOL_SPECS: Final[dict[str, ToolSpec]] = {
    "query_metrics": ToolSpec("query_metrics", "read", "tool_timeout_read_s", retries=1),
    "query_logs": ToolSpec("query_logs", "read", "tool_timeout_read_s", retries=1),
    "query_changes": ToolSpec("query_changes", "read", "tool_timeout_read_s", retries=1),
    "search_runbook": ToolSpec("search_runbook", "search", "tool_timeout_search_s", retries=1),
    "search_incidents": ToolSpec("search_incidents", "search", "tool_timeout_search_s", retries=1),
    # 执行类：不重试。重试会放大副作用
    "execute_action": ToolSpec("execute_action", "exec", "tool_timeout_exec_s", retries=0),
    "verify_health": ToolSpec("verify_health", "verify", "tool_timeout_verify_s", retries=1),
}

#: 回滚动作：只有映射表里的工具支持"反向执行"，其余记为不可回滚
ROLLBACK_TOOL: Final[dict[str, str | None]] = {
    "scale_out": "scale_in",
    "restart_pod": None,
    "restart_service": None,
    "cleanup_logs": None,
    "clear_disk": None,
    "flush_cache": None,
    "rollback_release": None,
    "noop": "noop",
}


def _scenarios() -> list[dict]:
    if not SCENARIO_DIR.exists():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SCENARIO_DIR.glob("*.json"))]


def _scenario_for(service: str) -> dict | None:
    for scenario in _scenarios():
        for alert in scenario.get("alerts", []):
            if isinstance(alert, dict) and alert.get("service") == service:
                return scenario
    return None


async def _latency() -> None:
    delay = getattr(get_settings(), "mock_tool_latency_ms", 0)
    if delay > 0:
        await asyncio.sleep(delay / 1000.0)


async def _query_metrics(service: str, metric: str | None = None, window: int = 300) -> dict[str, Any]:
    await _latency()
    scenario = _scenario_for(service)
    if scenario is None:
        raise ToolError("not_found", f"服务 {service} 没有指标数据")
    metrics = (scenario.get("mock") or {}).get("metrics") or {}
    if metric:
        metrics = {k: v for k, v in metrics.items() if k == metric}
    return {"service": service, "window": window, "metrics": metrics, "scenario": scenario.get("id")}


async def _query_logs(service: str, keyword: str | None = None, limit: int = 20) -> dict[str, Any]:
    await _latency()
    scenario = _scenario_for(service)
    if scenario is None:
        raise ToolError("not_found", f"服务 {service} 没有日志数据")
    lines = list((scenario.get("mock") or {}).get("logs") or [])
    if keyword:
        lines = [line for line in lines if keyword.lower() in line.lower()]
    return {"service": service, "lines": lines[:limit], "scenario": scenario.get("id")}


async def _query_changes(service: str, window: int = 300) -> dict[str, Any]:
    await _latency()
    scenario = _scenario_for(service)
    if scenario is None:
        raise ToolError("not_found", f"服务 {service} 没有变更数据")
    changes = list((scenario.get("mock") or {}).get("changes") or [])
    return {"service": service, "window": window, "changes": changes, "scenario": scenario.get("id")}


async def _search_runbook(symptom: str, service: str | None = None) -> dict[str, Any]:
    # RAG 还没接（runbooks 表为空），这里如实返回空结果，而不是编几段手册
    await _latency()
    return {"symptom": symptom, "service": service, "hits": [], "note": "runbooks 未接入"}


async def _search_incidents(symptom: str, service: str | None = None) -> dict[str, Any]:
    await _latency()
    return {"symptom": symptom, "service": service, "hits": [], "note": "历史工单库未接入"}


async def _execute_action(action: str, target: str, params: dict, token: str | None = None) -> dict[str, Any]:
    """mock 执行：固定延迟 + 可配置失败率（用于验证回滚）。"""
    settings = get_settings()
    await asyncio.sleep(getattr(settings, "mock_exec_delay_ms", 0) / 1000.0)
    rollback_of = action.startswith("rollback:")
    # 定向失败注入：演示/联调时可以精确指定"哪一步失败"，不靠随机率碰运气
    fail_actions = {
        item.strip() for item in str(getattr(settings, "mock_fail_actions", "")).split(",") if item.strip()
    }
    if action in fail_actions:
        raise ToolError("injected_failure", f"{action}@{target} 按 MOCK_FAIL_ACTIONS 定向注入失败")
    rate = (
        getattr(settings, "mock_rollback_failure_rate", 0.0)
        if rollback_of
        else getattr(settings, "mock_exec_failure_rate", 0.0)
    )
    if rate > 0 and random.random() < rate:
        raise ToolError("exec_failed", f"{action}@{target} 执行失败（mock 注入，rate={rate}）")
    return {
        "action": action,
        "target": target,
        "params": params,
        "applied": True,
        "effect": f"{action} 已在 {target} 上执行（mock）",
        "token_used": bool(token),
    }


async def _verify_health(service: str, checks: list[str] | None = None) -> dict[str, Any]:
    await _latency()
    return {"service": service, "checks": checks or ["http", "tcp"], "healthy": True, "note": "mock 健康检查"}


_IMPLS: Final[dict[str, Callable[..., Any]]] = {
    "query_metrics": _query_metrics,
    "query_logs": _query_logs,
    "query_changes": _query_changes,
    "search_runbook": _search_runbook,
    "search_incidents": _search_incidents,
    "execute_action": _execute_action,
    "verify_health": _verify_health,
}


async def call(tool: str, **kwargs: Any) -> ToolResult:
    """调用工具：超时 + 按类型重试 + 统一错误形状 + 指标打点。"""
    spec = TOOL_SPECS.get(tool)
    impl = _IMPLS.get(tool)
    if spec is None or impl is None:
        raise ToolError("unknown_tool", f"未知工具 {tool}")

    timeout = float(getattr(get_settings(), spec.timeout_attr, 30.0))
    trace_id = current_trace_id()
    attempts = 1 + spec.retries
    started = time.perf_counter()
    last_error: dict[str, str] | None = None

    for attempt in range(1, attempts + 1):
        try:
            data = await asyncio.wait_for(impl(**kwargs), timeout=timeout)
            elapsed = int((time.perf_counter() - started) * 1000)
            TOOL_CALLS.labels(tool=tool, result="ok").inc()
            TOOL_LATENCY.labels(tool=tool).observe(elapsed / 1000.0)
            log.info("tool_ok", tool=tool, attempt=attempt, latency_ms=elapsed, trace_id=trace_id)
            return ToolResult(True, tool, data, None, trace_id, elapsed, attempt)
        except TimeoutError:
            last_error = {"code": "timeout", "message": f"{tool} 超过 {timeout}s"}
        except ToolError as exc:
            last_error = {"code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001 —— 工具实现异常统一包装
            last_error = {"code": "internal", "message": f"{type(exc).__name__}: {exc}"}
        log.warning("tool_failed", tool=tool, attempt=attempt, error=last_error, trace_id=trace_id)
        if attempt < attempts:
            await asyncio.sleep(0.2 * attempt)

    elapsed = int((time.perf_counter() - started) * 1000)
    TOOL_CALLS.labels(tool=tool, result="error").inc()
    TOOL_LATENCY.labels(tool=tool).observe(elapsed / 1000.0)
    return ToolResult(False, tool, {}, last_error, trace_id, elapsed, attempts)


async def verify_health(service: str, checks: list[str] | None = None) -> ToolResult:
    return await call("verify_health", service=service, checks=checks)


async def execute_action(*, action: str, target: str, params: dict, token: str | None = None) -> ToolResult:
    return await call("execute_action", action=action, target=target, params=params, token=token)
