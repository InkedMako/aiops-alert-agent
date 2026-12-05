"""验证器：连续健康才 RESOLVED，任一不健康 → ESCALATED 且不自动重试执行。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.db import session_scope
from app.models import AuditLog, Incident
from app.services import audit, tools, verifier
from app.services import repository as repo


async def _verifying_incident(session, *, service: str = "order-api") -> uuid.UUID:
    incident = await repo.create_incident(
        session, title="IT-验证", severity="critical", dedup_key=f"it-{uuid.uuid4().hex[:8]}"
    )
    alert = await repo.add_alert(
        session,
        fingerprint=f"fp-{uuid.uuid4().hex[:8]}",
        service=service,
        alertname="DiskUsageHigh",
        severity="critical",
        labels={"service": service},
        starts_at=datetime.now(UTC),
        raw={},
    )
    await repo.link_alert(session, incident.id, alert.id, "primary")
    for event in ("alert_received", "dedup_done", "diagnosis_ok", "risk_low", "exec_ok"):
        await repo.transition(session, incident.id, event)
    return incident.id


def _ok(healthy: bool) -> tools.ToolResult:
    return tools.ToolResult(True, "verify_health", {"healthy": healthy}, None, "t", 3, 1)


def _err() -> tools.ToolResult:
    return tools.ToolResult(False, "verify_health", {}, {"code": "timeout", "message": "boom"}, "t", 3000, 2)


async def test_two_healthy_checks_resolve(db_required, monkeypatch):
    calls = {"n": 0}

    async def fake(service, checks=None):
        calls["n"] += 1
        return _ok(True)

    monkeypatch.setattr(verifier.tools, "verify_health", fake)

    async with session_scope() as session:
        incident_id = await _verifying_incident(session)
        report = await verifier.verify_incident(session, incident_id, attempts=2, interval_s=0)

    assert report.healthy is True
    assert report.state == "RESOLVED"
    assert calls["n"] == 2, "必须连续两次健康"
    assert report.resolved_at

    async with session_scope() as session:
        incident = await session.get(Incident, incident_id)
        assert incident.state == "RESOLVED"
        assert incident.resolved_at is not None
        assert incident.verification and incident.verification["healthy"] is True
        assert len(incident.verification["attempts"]) == 2
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.object_id == str(incident_id))))
            .scalars()
            .all()
        )
    verify_rows = [r for r in rows if r.action == audit.ACTION_VERIFY_RESULT]
    assert len(verify_rows) == 2


async def test_second_check_unhealthy_escalates(db_required, monkeypatch):
    calls = {"n": 0}

    async def fake(service, checks=None):
        calls["n"] += 1
        return _ok(calls["n"] == 1)  # 第一次健康，第二次不健康

    monkeypatch.setattr(verifier.tools, "verify_health", fake)

    async with session_scope() as session:
        incident_id = await _verifying_incident(session)
        report = await verifier.verify_incident(session, incident_id, attempts=3, interval_s=0)

    assert report.healthy is False
    assert report.state == "ESCALATED"
    assert calls["n"] == 2, "第一次不健康就应该停，不需要跑满"

    async with session_scope() as session:
        incident = await session.get(Incident, incident_id)
        assert incident.state == "ESCALATED"
        assert incident.escalated_reason and "未通过" in incident.escalated_reason
        assert incident.verification and incident.verification["healthy"] is False


async def test_tool_error_counts_as_unhealthy(db_required, monkeypatch):
    async def fake(service, checks=None):
        return _err()

    monkeypatch.setattr(verifier.tools, "verify_health", fake)

    async with session_scope() as session:
        incident_id = await _verifying_incident(session)
        report = await verifier.verify_incident(session, incident_id, attempts=2, interval_s=0)

    assert report.state == "ESCALATED"
    assert report.attempts[0].detail["error"]["code"] == "timeout"


async def test_requires_verifying_state(db_required):
    async with session_scope() as session:
        incident = await repo.create_incident(
            session, title="IT-验证-状态", severity="low", dedup_key=f"it-{uuid.uuid4().hex[:8]}"
        )
        with pytest.raises(verifier.VerificationError):
            await verifier.verify_incident(session, incident.id)


async def test_requires_linked_alert(db_required, monkeypatch):
    async def fake(service, checks=None):
        return _ok(True)

    monkeypatch.setattr(verifier.tools, "verify_health", fake)
    async with session_scope() as session:
        incident = await repo.create_incident(
            session, title="IT-验证-无告警", severity="low", dedup_key=f"it-{uuid.uuid4().hex[:8]}"
        )
        await repo.transition(session, incident.id, "alert_received")
        await repo.transition(session, incident.id, "dedup_done")
        await repo.transition(session, incident.id, "diagnosis_ok")
        await repo.transition(session, incident.id, "risk_low")
        await repo.transition(session, incident.id, "exec_ok")
        with pytest.raises(verifier.VerificationError, match="没有关联告警"):
            await verifier.verify_incident(session, incident.id, attempts=1, interval_s=0)


async def test_resolved_incident_cannot_be_verified_again(db_required, monkeypatch):
    async def fake(service, checks=None):
        return _ok(True)

    monkeypatch.setattr(verifier.tools, "verify_health", fake)
    async with session_scope() as session:
        incident_id = await _verifying_incident(session)
        await verifier.verify_incident(session, incident_id, attempts=1, interval_s=0)

    async with session_scope() as session:
        with pytest.raises(verifier.VerificationError):
            await verifier.verify_incident(session, incident_id, attempts=1, interval_s=0)
