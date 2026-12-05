"""持久化层回归测试：状态转移必须记录"变更前"的状态。

这里专门盯一个真实踩过的坑：SQLAlchemy 的 Core ``update()`` 默认
``synchronize_session="auto"``，会把 ORM 对象上的 ``state`` 同步成新值。
如果 ``from_state`` 在 UPDATE 之后才读，事件表里就会出现 ``DEDUPED → DEDUPED``
——状态机本身没错，但时间线不可读了。
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.db import session_scope
from app.models import IncidentEvent
from app.services import repository as repo


async def test_transition_records_previous_state(db_required):
    key = uuid.uuid4().hex
    async with session_scope() as session:
        incident = await repo.create_incident(session, title="t: X", severity="critical", dedup_key=key)
        incident_id = incident.id
        assert incident.state == "RECEIVED"

        await repo.transition(session, incident_id, "alert_received")
        await repo.transition(session, incident_id, "dedup_done")

    async with session_scope() as session:
        rows = (
            (
                await session.execute(
                    select(IncidentEvent)
                    .where(IncidentEvent.incident_id == incident_id)
                    .order_by(IncidentEvent.seq)
                )
            )
            .scalars()
            .all()
        )
        assert [(r.from_state, r.to_state, r.event) for r in rows] == [
            ("RECEIVED", "DEDUPED", "alert_received"),
            ("DEDUPED", "DIAGNOSING", "dedup_done"),
        ]
        for row in rows:
            assert row.from_state != row.to_state


async def test_transition_rejects_invalid_event(db_required):
    key = uuid.uuid4().hex
    async with session_scope() as session:
        incident = await repo.create_incident(session, title="t: X", severity="low", dedup_key=key)
        try:
            await repo.transition(session, incident.id, "approved")
        except repo.TransitionError as exc:
            assert "approved" in str(exc)
        else:  # pragma: no cover - 没抛错就是回归
            raise AssertionError("RECEIVED 状态下 approved 应被状态机拒绝")


async def test_append_event_retries_on_seq_collision(db_required, monkeypatch):
    """两个写者算出同一个 max+1 时，不能抛 IntegrityError 把整个转移搞挂。"""
    key = uuid.uuid4().hex
    async with session_scope() as session:
        incident = await repo.create_incident(session, title="t: seq", severity="low", dedup_key=key)
        await repo.append_event(
            session,
            incident_id=incident.id,
            from_state="RECEIVED",
            to_state="DEDUPED",
            event="alert_received",
        )

        real_next_seq = repo.next_seq
        calls = {"n": 0}

        async def flaky_next_seq(session_, incident_id):
            calls["n"] += 1
            if calls["n"] == 1:
                return 1  # 故意撞上已经存在的 seq=1
            return await real_next_seq(session_, incident_id)

        monkeypatch.setattr(repo, "next_seq", flaky_next_seq)
        row = await repo.append_event(
            session,
            incident_id=incident.id,
            from_state="DEDUPED",
            to_state="DIAGNOSING",
            event="dedup_done",
        )

    assert row.seq == 2
    assert calls["n"] >= 2
