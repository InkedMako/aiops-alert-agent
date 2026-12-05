"""统计口径测试：执行失败率、回滚成功率、审批时长、验证通过率、状态停留。

注意：统计是对全库聚合的，所以断言都用"前后差值"，不假设库里只有本用例的数据。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.db import session_scope
from app.models import Approval, Execution, Incident, User
from app.services import audit, stats
from app.services import repository as repo


async def _incident_with_plan(
    session, *, verification: dict | None = None
) -> tuple[uuid.UUID, uuid.UUID]:
    incident = await repo.create_incident(
        session, title="IT-stats", severity="critical", dedup_key=f"it-{uuid.uuid4().hex[:8]}"
    )
    for event in ("alert_received", "dedup_done"):
        await repo.transition(session, incident.id, event)
    diagnosis = await repo.save_diagnosis(
        session,
        incident_id=incident.id,
        root_cause="测试",
        confidence=0.8,
        evidence=[],
        model="test",
        prompt_tokens=1,
        completion_tokens=1,
        latency_ms=1,
    )
    await repo.transition(session, incident.id, "diagnosis_ok")
    plan = await repo.save_plan(
        session,
        diagnosis_id=diagnosis.id,
        actions=[{"tool": "cleanup_logs", "target": "db-01", "params": {}, "risk": "low"}],
        risk_level="low",
    )
    if verification is not None:
        incident.verification = verification
        await session.flush()
    return incident.id, plan.id


def _execution(session, plan_id, index: int, status: str, result: dict) -> None:
    session.add(
        Execution(
            plan_id=plan_id,
            action_index=index,
            idempotency_key=f"k-{uuid.uuid4().hex}",
            target="db-01",
            status=status,
            result=result,
        )
    )


async def test_execution_and_rollback_rates(db_required):
    async with session_scope() as session:
        before_exec = await stats.execution_stats(session)
        before_rb = await stats.rollback_stats(session)
        _, plan_id = await _incident_with_plan(session)
        _execution(session, plan_id, 0, "succeeded", {"rollback": "ok"})
        _execution(session, plan_id, 1, "succeeded", {"rollback": "failed"})
        _execution(session, plan_id, 2, "succeeded", {"rollback": "unrecoverable"})
        _execution(session, plan_id, 3, "failed", {"error": {"code": "exec_failed"}})
        await session.flush()

        exec_stats = await stats.execution_stats(session)
        rollback_stats = await stats.rollback_stats(session)

    assert exec_stats["total"] - before_exec["total"] == 4
    assert exec_stats["by_status"]["failed"] - before_exec["by_status"].get("failed", 0) == 1
    # 不可回滚的动作不进成功率分母
    assert rollback_stats["attempted"] - before_rb["attempted"] == 2
    assert rollback_stats["succeeded"] - before_rb["succeeded"] == 1
    assert rollback_stats["unrecoverable"] - before_rb["unrecoverable"] == 1


async def test_verification_pass_rate(db_required):
    async with session_scope() as session:
        before = await stats.verification_stats(session)
        await _incident_with_plan(session, verification={"healthy": True, "attempts": []})
        await _incident_with_plan(session, verification={"healthy": False, "attempts": []})
        await session.flush()
        result = await stats.verification_stats(session)
    assert result["verified_incidents"] - before["verified_incidents"] == 2
    assert result["healthy"] - before["healthy"] == 1


async def test_approval_counts_and_latency(db_required):
    async with session_scope() as session:
        before = await stats.approval_stats(session)
        incident_id, plan_id = await _incident_with_plan(session)
        await repo.transition(session, incident_id, "risk_medium_or_high")
        # 把"进入审批"的事件时间推前 120s，构造真实的等待时长
        risk_event_id = (
            await session.execute(
                text(
                    "select id from incident_events where incident_id=:iid "
                    "and event='risk_medium_or_high' order by seq desc limit 1"
                ),
                {"iid": incident_id},
            )
        ).scalar_one()
        await session.execute(
            text("update incident_events set created_at = now() - interval '120 seconds' where id=:id"),
            {"id": risk_event_id},
        )
        await session.flush()
        await repo.transition(session, incident_id, "approved")

        user = User(name=f"t_stat_{uuid.uuid4().hex[:6]}", role="sre", active=True)
        session.add(user)
        await session.flush()
        for decision in ("approved", "rejected"):
            session.add(
                Approval(
                    plan_id=plan_id,
                    approver_id=user.id,
                    decision=decision,
                    plan_hash="x" * 64,
                )
            )
        await session.flush()

        result = await stats.approval_stats(session)
        gap = (
            await session.execute(
                text(
                    "select extract(epoch from (a.created_at - r.created_at)) "
                    "from incident_events r join incident_events a "
                    "on a.incident_id = r.incident_id "
                    "where r.incident_id=:iid and r.event='risk_medium_or_high' and a.event='approved'"
                ),
                {"iid": incident_id},
            )
        ).scalar_one()

    assert result["decisions"]["approved"] - before["decisions"].get("approved", 0) == 1
    assert result["decisions"]["rejected"] - before["decisions"].get("rejected", 0) == 1
    assert result["latency"]["samples"] - before["latency"]["samples"] == 1
    assert result["latency"]["avg_s"] is not None
    assert gap >= 100


async def test_state_dwell_uses_event_gaps(db_required):
    async with session_scope() as session:
        before = await stats.state_dwell(session)
        before_map = {row["state"]: row["samples"] for row in before}

        incident_id, _ = await _incident_with_plan(session)
        dedup_event = (
            await session.execute(
                text(
                    "select id from incident_events where incident_id=:iid "
                    "and to_state='DEDUPED' order by seq limit 1"
                ),
                {"iid": incident_id},
            )
        ).scalar_one()
        await session.execute(
            text("update incident_events set created_at = now() - interval '120 seconds' where id=:id"),
            {"id": dedup_event},
        )
        await session.flush()
        after = await stats.state_dwell(session)
        gap = (
            await session.execute(
                text(
                    "select extract(epoch from (n.created_at - d.created_at)) "
                    "from incident_events d join incident_events n on n.incident_id = d.incident_id "
                    "where d.incident_id=:iid and d.to_state='DEDUPED' and n.seq = d.seq + 1"
                ),
                {"iid": incident_id},
            )
        ).scalar_one()

    after_map = {row["state"]: row["samples"] for row in after}
    assert after_map.get("DEDUPED", 0) - before_map.get("DEDUPED", 0) >= 1
    assert gap >= 100
    dedup_row = next(row for row in after if row["state"] == "DEDUPED")
    assert dedup_row["avg_s"] is not None
    assert dedup_row["p50_s"] is not None


async def test_summary_has_all_sections(db_required):
    async with session_scope() as session:
        data = await stats.summary(session)
    for key in ("generated_at", "executions", "rollback", "approval", "verification", "state_dwell"):
        assert key in data


async def test_audit_log_is_append_only(db_required):
    """审计表默认只能 INSERT：UPDATE/DELETE 被 DB 触发器拒绝。"""
    async with session_scope() as session:
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action="immutable_test",
            object_type="incident",
            object_id=str(uuid.uuid4()),
            reason="只追加测试",
        )
        row_id = (
            await session.execute(
                text(
                    "select id from audit_log where action='immutable_test' "
                    "order by created_at desc limit 1"
                )
            )
        ).scalar_one()

    async with session_scope() as session:
        with pytest.raises(Exception) as excinfo:
            await session.execute(
                text("update audit_log set reason='tampered' where id=:id"), {"id": row_id}
            )
    assert "append-only" in str(excinfo.value)

    # 维护场景：显式关掉保护（只在本事务内），允许清理历史测试数据
    async with session_scope() as session:
        await session.execute(text("set local app.audit_append_only = 'off'"))
        await session.execute(text("delete from audit_log where id=:id"), {"id": row_id})


async def test_metrics_gauges_refresh_from_db(db_required):
    from app.core.metrics import INCIDENTS_BY_STATE, refresh_gauges

    async with session_scope() as session:
        await refresh_gauges(session)
    body = INCIDENTS_BY_STATE.collect()
    assert body
    assert any(len(family.samples) > 0 for family in body)


def test_incident_model_has_verification_field():
    assert Incident.__table__.c.verification is not None


def test_stats_module_is_importable_without_db():
    assert hasattr(stats, "summary")
    assert datetime.now(UTC) - timedelta(seconds=1) < datetime.now(UTC)
