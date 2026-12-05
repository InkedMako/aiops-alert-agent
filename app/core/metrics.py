"""Prometheus 指标：只暴露"能指导动作"的几个，不做全量埋点。

指标命名遵循 Prometheus 惯例：``_total`` 计数、``_seconds`` 直方图。
``/metrics`` 由 ``app.main`` 挂载，供 Locust 压测与后续告警自监控使用。
"""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

# 接入层
HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP 请求数，按方法/路径/状态码分组",
    ["method", "path", "status"],
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP 请求耗时（秒）",
    ["path"],
    # 覆盖 5ms–10s，够看 P50/P95/P99
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

# 业务侧
WEBHOOK_ALERTS = Counter(
    "webhook_alerts_total",
    "接收到的告警条数，按结果分组（accepted/rejected/deduped）",
    ["result"],
)
LLM_CALLS = Counter("llm_calls_total", "模型调用次数，按 provider 与结果分组", ["provider", "result"])
LLM_LATENCY = Histogram(
    "llm_request_duration_seconds",
    "模型调用耗时（秒）",
    ["provider"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0),
)
QUEUE_DEPTH = Gauge("diagnose_queue_depth", "诊断队列积压（待处理的 incident 数）")
INFLIGHT = Gauge("incidents_inflight", "当前处于非终态的 incident 数")

# 工具网关（6.4）：失败率与耗时要能按工具看
TOOL_CALLS = Counter("tool_calls_total", "工具调用次数，按工具与结果分组", ["tool", "result"])
INCIDENTS_BY_STATE = Gauge(
    "incidents_by_state",
    "当前各状态工单数（抓取时从库里刷新，不靠内存维护）",
    ["state"],
)

TOOL_LATENCY = Histogram(
    "tool_call_duration_seconds",
    "工具调用耗时（秒）",
    ["tool"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0),
)


async def refresh_gauges(session) -> None:
    """抓取 /metrics 时用库里的真实状态刷新在途/队列指标。

    只读聚合，量级可控（incidents 表按状态分组的 12 行）。
    """
    from sqlalchemy import text

    from app.services.states import TERMINAL_STATES

    rows = (await session.execute(text("select state, count(*) from incidents group by state"))).all()
    INCIDENTS_BY_STATE.clear()
    inflight = 0
    diagnosing = 0
    for state, count in rows:
        INCIDENTS_BY_STATE.labels(state=str(state)).set(int(count))
        if str(state) not in TERMINAL_STATES:
            inflight += int(count)
        if str(state) == "DIAGNOSING":
            diagnosing = int(count)
    INFLIGHT.set(inflight)
    # QUEUE_DEPTH 的口径：待处理诊断的工单数（不再是"死指标"）
    QUEUE_DEPTH.set(diagnosing)


def render_metrics() -> tuple[bytes, str]:
    """返回 (body, content_type)，供 FastAPI Response 直接使用。"""
    return generate_latest(), CONTENT_TYPE_LATEST
