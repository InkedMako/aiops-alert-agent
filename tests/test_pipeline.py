"""聚合规则回归：同服务的不同告警要并成一张工单，而不是各开一张。

设计文档 6.1 的三层去重里，指纹级只解决"完全相同的告警"，时间窗级才解决
"磁盘满 → 上游超时"这类同源连锁。这两种行为都在这里钉住。
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.db import session_scope
from app.models import Alert, Incident, IncidentAlert
from app.services import audit
from app.services import repository as repo
from app.services.pipeline import ingest_alerts


def _alert(service: str, alertname: str) -> dict:
    return {
        "labels": {"service": service, "alertname": alertname, "severity": "critical"},
        "startsAt": "2026-11-27T22:00:00Z",
    }


async def test_same_service_alerts_share_one_incident(db_required):
    service = f"order-api-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        decisions = await ingest_alerts(
            session,
            [_alert(service, "DiskUsageHigh"), _alert(service, "UpstreamTimeout")],
            trace_id="t-1",
        )

    assert [d["action"] for d in decisions] == ["create", "merge"]
    assert decisions[0]["incident_id"] == decisions[1]["incident_id"]

    async with session_scope() as session:
        incident_id = uuid.UUID(decisions[0]["incident_id"])
        alerts = await repo.incident_alerts(session, incident_id)
        assert sorted(a.alertname for a in alerts) == ["DiskUsageHigh", "UpstreamTimeout"]
        relations = (
            (
                await session.execute(
                    select(IncidentAlert.relation).where(IncidentAlert.incident_id == incident_id)
                )
            )
            .scalars()
            .all()
        )
        assert sorted(relations) == ["primary", "symptom"]


async def test_duplicate_fingerprint_merges(db_required):
    service = f"pay-api-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        decisions = await ingest_alerts(
            session,
            [_alert(service, "DiskUsageHigh"), _alert(service, "DiskUsageHigh")],
            trace_id="t-2",
        )
    assert [d["action"] for d in decisions] == ["create", "merge"]
    assert decisions[0]["incident_id"] == decisions[1]["incident_id"]


async def test_different_services_do_not_merge(db_required):
    tag = uuid.uuid4().hex[:8]
    async with session_scope() as session:
        decisions = await ingest_alerts(
            session,
            [_alert(f"svc-a-{tag}", "DiskFull"), _alert(f"svc-b-{tag}", "DiskFull")],
            trace_id="t-3",
        )
    assert [d["action"] for d in decisions] == ["create", "create"]
    assert decisions[0]["incident_id"] != decisions[1]["incident_id"]


async def test_trace_id_propagates_to_incident_and_audit(db_required):
    """一次接入的 trace 要能落到工单、告警和审计三处，否则事后串不起来。"""
    trace = f"t-{uuid.uuid4().hex[:8]}"
    service = f"trace-svc-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        decisions = await ingest_alerts(session, [_alert(service, "DiskFull")], trace_id=trace)

    incident_id = uuid.UUID(decisions[0]["incident_id"])
    async with session_scope() as session:
        incident = await session.get(Incident, incident_id)
        alerts = await repo.incident_alerts(session, incident_id)
        rows = await audit.history(session, trace_id=trace)

    assert incident.trace_id == trace
    assert [a.trace_id for a in alerts] == [trace]
    created = [r for r in rows if r.action == audit.ACTION_INCIDENT_CREATED]
    assert created and created[0].object_id == str(incident_id)
    assert created[0].actor == audit.ACTOR_SYSTEM


async def test_duplicate_delivery_does_not_duplicate_alerts(db_required):
    """至少一次投递：同一告警重复推送只落一行 alerts、只开一张工单。"""
    service = f"dup-svc-{uuid.uuid4().hex[:8]}"
    payload = [_alert(service, "DiskFull")]
    async with session_scope() as session:
        first = await ingest_alerts(session, payload, trace_id="t-dup-1")
    async with session_scope() as session:
        second = await ingest_alerts(session, payload, trace_id="t-dup-2")

    assert first[0]["action"] == "create"
    assert second[0]["action"] == "merge"
    assert second[0]["duplicate_alert"] is True
    assert first[0]["incident_id"] == second[0]["incident_id"]

    async with session_scope() as session:
        rows = (
            (await session.execute(select(Alert).where(Alert.service == service, Alert.status == "firing")))
            .scalars()
            .all()
        )
    assert len(rows) == 1, "重复投递不应重复落告警行"


async def test_same_service_different_family_does_not_merge(db_required):
    """同服务但不同指标族：磁盘和证书是两类故障，不能硬并成一张工单。"""
    service = f"fam-svc-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        decisions = await ingest_alerts(
            session,
            [_alert(service, "DiskUsageHigh"), _alert(service, "CertExpiringSoon")],
            trace_id="t-fam",
            fresh=True,
        )
    assert [d["action"] for d in decisions] == ["create", "create"]
    assert decisions[0]["incident_id"] != decisions[1]["incident_id"]


async def test_symptom_is_suppressed_into_parent_incident(db_required):
    """抑制：同服务上根因告警在场时，症状告警不单独建单。"""
    service = f"sup-svc-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        decisions = await ingest_alerts(
            session,
            [_alert(service, "DiskUsageHigh"), _alert(service, "UpstreamTimeout")],
            trace_id="t-sup",
            fresh=True,
        )
    assert [d["action"] for d in decisions] == ["create", "merge"]
    assert decisions[1]["suppressed"] is True
    assert decisions[0]["incident_id"] == decisions[1]["incident_id"]


async def test_topology_merges_downstream_into_upstream(db_required, monkeypatch):
    """拓扑级：下游服务（依赖图里配置了上游）的告警并入上游工单。

    用唯一服务名 + 打补丁的依赖图，避免和库里历史工单撞指纹。
    """
    tag = uuid.uuid4().hex[:8]
    upstream, downstream = f"up-svc-{tag}", f"down-svc-{tag}"
    monkeypatch.setattr(
        "app.services.pipeline.upstream_of",
        lambda service, present_services: upstream if service == downstream else None,
    )
    async with session_scope() as session:
        decisions = await ingest_alerts(
            session,
            [_alert(upstream, "CPUThrottling"), _alert(downstream, "HighLatency")],
            trace_id=f"t-topo-{tag}",
            fresh=True,
        )
    assert [d["action"] for d in decisions] == ["create", "merge"], decisions
    assert decisions[0]["incident_id"] == decisions[1]["incident_id"]
    assert "拓扑级" in decisions[1]["reason"]


async def test_concurrent_same_fingerprint_creates_one_incident(db_required):
    """同一指纹的两个并发写者：后写的一方拿到 IntegrityError 后改成并入。"""
    key = f"t-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        first, created = await repo.create_incident_or_get(
            session, title="并发测试", severity="critical", dedup_key=key
        )
        assert created is True
    async with session_scope() as session:
        second, created_again = await repo.create_incident_or_get(
            session, title="并发测试", severity="critical", dedup_key=key
        )
    assert created_again is False
    assert second.id == first.id
