"""审计写入器与 trace 上下文的测试（需要 PostgreSQL）。"""

from __future__ import annotations

import uuid

import pytest

from app.core.trace import current_trace_id, new_trace_id, set_trace_id
from app.db import session_scope
from app.services import audit

# asyncio_mode=auto，async 用例不用逐条挂 mark；同步用例别挂，否则 pytest 会告警


async def test_write_defaults_trace_from_context(db_required):
    trace = new_trace_id()
    set_trace_id(trace)
    object_id = f"test-{uuid.uuid4().hex[:8]}"

    async with session_scope() as session:
        row = await audit.write(
            session,
            actor=audit.ACTOR_HUMAN,
            action=audit.ACTION_MANUAL_TAKEOVER,
            object_type="incident",
            object_id=object_id,
            reason="值班接手",
        )
        stored_trace = row.trace_id

    assert stored_trace == trace  # 没显式传 trace_id 时从上下文取


async def test_explicit_trace_wins_and_rows_are_readable(db_required):
    set_trace_id(new_trace_id())  # 上下文里是另一个 trace，显式传的应覆盖
    trace = new_trace_id()
    object_id = f"test-{uuid.uuid4().hex[:8]}"

    async with session_scope() as session:
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_EXECUTION_STARTED,
            object_type="execution",
            object_id=object_id,
            trace_id=trace,
            before=audit.snapshot(status="pending"),
            after=audit.snapshot(status="running", target="order-api"),
        )

    async with session_scope() as session:
        rows = await audit.history(session, object_type="execution", object_id=object_id)
        by_trace = await audit.history(session, trace_id=trace)

    assert len(rows) == 1
    assert rows[0].actor == "system"
    assert rows[0].before == {"status": "pending"}
    assert rows[0].after == {"status": "running", "target": "order-api"}
    assert any(r.object_id == object_id for r in by_trace)


async def test_invalid_actor_is_rejected(db_required):
    async with session_scope() as session:
        with pytest.raises(audit.AuditError, match="actor"):
            await audit.write(
                session,
                actor="robot",  # 不在 system/model/human 里
                action=audit.ACTION_EXECUTION_STARTED,
                object_type="incident",
                object_id="x",
            )


async def test_empty_action_is_rejected(db_required):
    async with session_scope() as session:
        with pytest.raises(audit.AuditError, match="action"):
            await audit.write(
                session,
                actor=audit.ACTOR_SYSTEM,
                action="   ",
                object_type="incident",
                object_id="x",
            )


def test_snapshot_keeps_falsy_but_drops_none():
    snap = audit.snapshot(a=1, b=0, c=False, d="", e=None)
    assert snap == {"a": 1, "b": 0, "c": False, "d": ""}


def test_trace_context_defaults_to_unknown_when_unset():
    set_trace_id("")
    assert current_trace_id() == "unknown"
