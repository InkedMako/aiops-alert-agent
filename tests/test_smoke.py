import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_healthz(client):
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_webhook_rejects_bad_token(client):
    resp = await client.post("/webhook/alertmanager", json={"version": "4", "alerts": []})
    assert resp.status_code == 401


async def test_webhook_accepts_and_counts_unique_keys(client, db_required):
    # 服务名带随机后缀：库里的数据不会被前一次跑批"污染"，断言才可重复
    tag = uuid.uuid4().hex[:8]
    svc_a, svc_b = f"order-api-{tag}", f"pay-api-{tag}"
    payload = {
        "version": "4",
        "status": "firing",
        "groupKey": f"g-{tag}",
        "alerts": [
            {"status": "firing", "labels": {"service": svc_a, "alertname": "DiskUsageHigh"}},
            {"status": "firing", "labels": {"service": svc_a, "alertname": "DiskUsageHigh"}},
            {"status": "firing", "labels": {"service": svc_b, "alertname": "UpstreamTimeout"}},
        ],
    }
    resp = await client.post(
        "/webhook/alertmanager",
        json=payload,
        headers={"Authorization": "Bearer dev-token"},
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["accepted"] == 3
    assert body["unique_keys"] == 2
    assert body["trace_id"]
    # 落库 + 去重：两条同指纹只建一个工单，第三条并入已有工单
    assert [d["action"] for d in body["decisions"]] == ["create", "merge", "create"]
    assert len({d["incident_id"] for d in body["decisions"]}) == 2
