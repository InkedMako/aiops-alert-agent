"""reaper 的行为：卡住的工单要能被收尾，且不能误伤正常工单。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.db import session_scope
from app.models import AuditLog, Incident
from app.services import audit
from app.services import repository as repo
from app.services.reaper import find_stale, reap_stale


async def _make_incident(session, state: str, *, age_s: int = 3600) -> uuid.UUID:
    incident = await repo.create_incident(
        session,
        title=f"IT-reaper-{uuid.uuid4().hex[:6]}",
        severity="critical",
        dedup_key=f"it-{uuid.uuid4().hex[:8]}",
    )
    old = datetime.now(UTC) - timedelta(seconds=age_s)
    await session.execute(
        update(Incident).where(Incident.id == incident.id).values(state=state, updated_at=old)
    )
    await session.flush()
    return incident.id


async def test_stale_diagnosing_becomes_degraded(db_required):
    async with session_scope() as session:
        incident_id = await _make_incident(session, "DIAGNOSING")
        reaped = await reap_stale(session, stale_after_s=900, incident_ids=[incident_id])

    hit = [r for r in reaped if r.incident_id == str(incident_id)]
    assert hit and hit[0].from_state == "DIAGNOSING" and hit[0].to_state == "DEGRADED"

    async with session_scope() as session:
        incident = await session.get(Incident, incident_id)
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.object_id == str(incident_id))))
            .scalars()
            .all()
        )
    assert incident.state == "DEGRADED"
    assert any(r.action == audit.ACTION_INCIDENT_DEGRADED and r.actor == "system" for r in rows)


async def test_stale_executing_escalates_instead_of_retrying(db_required):
    """执行链路半途中断不能自动重试，必须交给人——ESCALATED 而不是回退重跑。"""
    async with session_scope() as session:
        incident_id = await _make_incident(session, "EXECUTING")
        reaped = await reap_stale(session, stale_after_s=900, incident_ids=[incident_id])

    hit = [r for r in reaped if r.incident_id == str(incident_id)]
    assert hit and hit[0].to_state == "ESCALATED" and hit[0].event == "manual_takeover"

    async with session_scope() as session:
        assert (await session.get(Incident, incident_id)).state == "ESCALATED"


async def test_fresh_incident_is_not_reaped(db_required):
    async with session_scope() as session:
        incident_id = await _make_incident(session, "DIAGNOSING", age_s=5)
        stale = await find_stale(session, stale_after_s=900, incident_ids=[incident_id])

    assert all(i.id != incident_id for i in stale)

    async with session_scope() as session:
        assert (await session.get(Incident, incident_id)).state == "DIAGNOSING"


async def test_dry_run_changes_nothing(db_required):
    async with session_scope() as session:
        incident_id = await _make_incident(session, "VERIFYING")
        reaped = await reap_stale(session, stale_after_s=900, dry_run=True, incident_ids=[incident_id])

    assert any(r.incident_id == str(incident_id) for r in reaped)

    async with session_scope() as session:
        assert (await session.get(Incident, incident_id)).state == "VERIFYING"


async def test_terminal_incident_is_ignored(db_required):
    async with session_scope() as session:
        incident_id = await _make_incident(session, "RESOLVED")
        reaped = await reap_stale(session, stale_after_s=0, incident_ids=[incident_id])

    assert all(r.incident_id != str(incident_id) for r in reaped)
