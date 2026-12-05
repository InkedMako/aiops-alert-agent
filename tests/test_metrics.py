"""指标端点与埋点的单测：/metrics 可抓、拒绝路径有计数、探活不进指标。"""

from __future__ import annotations

import uuid

import httpx
import pytest
from httpx import ASGITransport

from app.main import app


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_metrics_endpoint_exposes_core_series(client: httpx.AsyncClient) -> None:
    resp = await client.get("/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    body = resp.text
    for name in (
        "http_requests_total",
        "http_request_duration_seconds",
        "webhook_alerts_total",
        "llm_calls_total",
        "diagnose_queue_depth",
    ):
        assert name in body


async def test_rejected_webhook_increments_rejected_counter(client: httpx.AsyncClient) -> None:
    before = await _counter_value(client, 'webhook_alerts_total{result="rejected"}')
    resp = await client.post(
        "/webhook/alertmanager", json={"alerts": []}, headers={"Authorization": "Bearer wrong"}
    )
    assert resp.status_code == 401
    after = await _counter_value(client, 'webhook_alerts_total{result="rejected"}')
    assert after == before + 1


async def test_accepted_webhook_increments_per_alert(client: httpx.AsyncClient, db_required) -> None:
    before = await _counter_value(client, 'webhook_alerts_total{result="accepted"}')
    # 服务名带随机后缀：否则测试告警会被 300s 去重窗口并进库里的真实工单
    svc = f"metrics-svc-{uuid.uuid4().hex[:8]}"
    payload = {
        "alerts": [
            {"labels": {"alertname": "DiskFull", "service": svc}},
            {"labels": {"alertname": "DiskFull", "service": svc}},
        ]
    }
    resp = await client.post(
        "/webhook/alertmanager", json=payload, headers={"Authorization": "Bearer dev-token"}
    )
    assert resp.status_code == 202
    after = await _counter_value(client, 'webhook_alerts_total{result="accepted"}')
    assert after == before + 2


async def test_healthz_is_not_metered(client: httpx.AsyncClient) -> None:
    for _ in range(3):
        assert (await client.get("/healthz")).status_code == 200
    metrics = (await client.get("/metrics")).text
    assert 'path="/healthz"' not in metrics


async def test_http_requests_recorded_for_webhook(client: httpx.AsyncClient, db_required) -> None:
    await client.post(
        "/webhook/alertmanager",
        json={"alerts": [{"labels": {"service": f"metered-svc-{uuid.uuid4().hex[:8]}"}}]},
        headers={"Authorization": "Bearer dev-token"},
    )
    metrics = (await client.get("/metrics")).text
    assert 'http_requests_total{method="POST",path="/webhook/alertmanager",status="202"}' in metrics


async def _counter_value(client: httpx.AsyncClient, series: str) -> float:
    """从 /metrics 文本里读出某条时间序列的当前值，缺失按 0 处理。"""
    for line in (await client.get("/metrics")).text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return 0.0
