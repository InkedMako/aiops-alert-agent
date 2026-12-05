"""执行器：幂等、快照、令牌、部分失败回滚。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, update

from app.db import session_scope
from app.models import AuditLog, Execution, Incident, User
from app.services import approvals as approval_svc
from app.services import audit, executor, tools
from app.services import repository as repo
from app.services.llm import LLMResult  # noqa: F401  （保留：未来如需 fake llm）

CLEANUP = {"tool": "cleanup_logs", "target": "db-01", "params": {}, "risk": "low"}
SCALE_OUT = {"tool": "scale_out", "target": "api-01", "params": {"replicas": 3}, "risk": "medium"}
CLEAR_DISK = {"tool": "clear_disk", "target": "db-01", "params": {}, "risk": "medium"}
RESTART = {"tool": "restart_service", "target": "postgres", "params": {}, "risk": "high"}


async def _plan(session, actions: list[dict], risk: str) -> tuple[uuid.UUID, uuid.UUID]:
    incident = await repo.create_incident(
        session, title="IT-exec", severity="critical", dedup_key=f"it-{uuid.uuid4().hex[:8]}"
    )
    await repo.transition(session, incident.id, "alert_received")
    await repo.transition(session, incident.id, "dedup_done")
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
    plan = await repo.save_plan(session, diagnosis_id=diagnosis.id, actions=actions, risk_level=risk)
    if risk in ("medium", "high"):
        await repo.transition(session, incident.id, "risk_medium_or_high")
    return incident.id, plan.id


async def _approve(session, plan_id, *, name="t_exec_sre") -> str:
    user = (await session.execute(select(User).where(User.name == name))).scalar_one_or_none()
    if user is None:
        user = User(name=name, role="sre", active=True)
        session.add(user)
        await session.flush()
    for _ in range(3):
        outcome = await approval_svc.approve(session, plan_id, actor_name=name, comment="ok")
        if outcome.token:
            return outcome.token
    raise AssertionError("拿不到令牌")


def _result(ok: bool, data: dict | None = None, error: dict | None = None) -> tools.ToolResult:
    return tools.ToolResult(ok, "execute_action", data or {}, error, "t", 1, 1)


async def test_low_risk_runs_without_token_and_reaches_verifying(db_required):
    """低风险方案从 PROPOSED 自动放行，不需要令牌。"""
    async with session_scope() as session:
        incident_id, plan_id = await _plan(
            session,
            [{"tool": "flush_cache", "target": "api-01", "params": {}, "risk": "low"}],
            "low",
        )
        report = await executor.execute_plan(session, plan_id)
        assert report.state == "VERIFYING"
        assert report.token_checked is True
        assert len(report.executed) == 1

    async with session_scope() as session:
        incident = await session.get(Incident, incident_id)
        rows = (await session.execute(select(Execution).where(Execution.plan_id == plan_id))).scalars().all()
        assert incident.state == "VERIFYING"
        assert len(rows) == 1 and rows[0].status == "succeeded"
        assert rows[0].snapshot and rows[0].snapshot["target"] == "api-01"


async def test_medium_risk_cannot_run_before_approval(db_required):
    async with session_scope() as session:
        _, plan_id = await _plan(session, [SCALE_OUT], "medium")
        with pytest.raises(executor.ExecutionError, match="不能执行|未通过审批"):
            await executor.execute_plan(session, plan_id, token="deadbeef")


async def test_approved_plan_rejects_bad_token(db_required):
    async with session_scope() as session:
        _, plan_id = await _plan(session, [SCALE_OUT], "medium")
        token = await _approve(session, plan_id)
        assert token
        with pytest.raises(executor.TokenInvalid):
            await executor.execute_plan(session, plan_id, token="deadbeef")
        with pytest.raises(executor.TokenInvalid):
            await executor.execute_plan(session, plan_id, token=None)


async def test_approved_plan_executes_and_replay_is_idempotent(db_required):
    async with session_scope() as session:
        incident_id, plan_id = await _plan(session, [SCALE_OUT], "medium")
        token = await _approve(session, plan_id)
        report = await executor.execute_plan(session, plan_id, token=token)
        assert report.state == "VERIFYING" and report.token_checked
        assert len(report.executed) == 1

    async with session_scope() as session:
        rows = (await session.execute(select(Execution).where(Execution.plan_id == plan_id))).scalars().all()
        assert len(rows) == 1

    # 模拟"消息重复投递"：把工单退回 EXECUTING，再执行一次同一个令牌
    async with session_scope() as session:
        await session.execute(update(Incident).where(Incident.id == incident_id).values(state="EXECUTING"))
        await session.flush()
        replay = await executor.execute_plan(session, plan_id, token=token)
        assert replay.executed == []
        assert len(replay.skipped) == 1

    async with session_scope() as session:
        rows = (await session.execute(select(Execution).where(Execution.plan_id == plan_id))).scalars().all()
        assert len(rows) == 1, "同一 attempt 不能重复写执行行"


async def test_partial_failure_rolls_back_succeeded_reversible_action(db_required, monkeypatch):
    calls: list[str] = []

    async def fake_execute(*, action, target, params, token=None):
        calls.append(action)
        if action == "clear_disk":
            return _result(False, error={"code": "exec_failed", "message": "boom"})
        return _result(True, data={"applied": True})

    monkeypatch.setattr(executor.tools, "execute_action", fake_execute)

    async with session_scope() as session:
        incident_id, plan_id = await _plan(session, [SCALE_OUT, CLEAR_DISK], "medium")
        token = await _approve(session, plan_id)
        report = await executor.execute_plan(session, plan_id, token=token)

    assert report.state == "ROLLED_BACK"
    assert [i.tool for i in report.rolled_back] == ["scale_out"]
    assert calls == ["scale_out", "clear_disk", "rollback:scale_in"]

    async with session_scope() as session:
        assert (await session.get(Incident, incident_id)).state == "ROLLED_BACK"
        rows = {
            row.action_index: row
            for row in (
                await session.execute(select(Execution).where(Execution.plan_id == plan_id))
            ).scalars()
        }
        audit_actions = [
            row.action
            for row in (
                await session.execute(select(AuditLog).where(AuditLog.object_id == str(incident_id)))
            ).scalars()
        ]
    # 回滚结果必须落到 executions 上，否则"回滚成功率"只能靠人记
    assert rows[0].status == "rolled_back"
    assert rows[0].result["rollback"] == "ok"
    assert rows[0].result["rollback_tool"] == "scale_in"
    assert rows[1].status == "failed"
    assert audit.ACTION_INCIDENT_ROLLED_BACK in audit_actions


async def test_rollback_failure_escalates(db_required, monkeypatch):
    async def fake_execute(*, action, target, params, token=None):
        if action in ("clear_disk", "rollback:scale_in"):
            return _result(False, error={"code": "exec_failed", "message": "boom"})
        return _result(True, data={"applied": True})

    monkeypatch.setattr(executor.tools, "execute_action", fake_execute)

    async with session_scope() as session:
        incident_id, plan_id = await _plan(session, [SCALE_OUT, CLEAR_DISK], "medium")
        token = await _approve(session, plan_id)
        report = await executor.execute_plan(session, plan_id, token=token)

    assert report.state == "ESCALATED"
    async with session_scope() as session:
        assert (await session.get(Incident, incident_id)).state == "ESCALATED"
        audit_actions = [
            row.action
            for row in (
                await session.execute(select(AuditLog).where(AuditLog.object_id == str(incident_id)))
            ).scalars()
        ]
    assert audit.ACTION_INCIDENT_ESCALATED in audit_actions
    assert audit.ACTION_NOTIFY_SENT in audit_actions, "回滚失败必须留通知审计（哪怕通道没配）"


async def test_unrecoverable_action_is_not_faked(db_required, monkeypatch):
    """cleanup_logs 不可回滚：失败时必须明确标 unrecoverable，不能假装回滚成功。"""

    async def fake_execute(*, action, target, params, token=None):
        if action == "clear_disk":
            return _result(False, error={"code": "exec_failed", "message": "boom"})
        return _result(True, data={"applied": True})

    monkeypatch.setattr(executor.tools, "execute_action", fake_execute)

    async with session_scope() as session:
        _, plan_id = await _plan(session, [CLEANUP, CLEAR_DISK], "medium")
        token = await _approve(session, plan_id)
        report = await executor.execute_plan(session, plan_id, token=token)

    assert report.state == "ROLLED_BACK"
    assert [i.tool for i in report.unrecoverable] == ["cleanup_logs"]
    assert report.rolled_back == []

    async with session_scope() as session:
        row = (
            await session.execute(
                select(Execution).where(Execution.plan_id == plan_id, Execution.action_index == 0)
            )
        ).scalar_one()
    assert row.status == "succeeded", "不可回滚 ≠ 回滚成功，状态不能改"
    assert row.result["rollback"] == "unrecoverable"


async def test_wrong_state_is_rejected(db_required):
    async with session_scope() as session:
        incident_id, plan_id = await _plan(session, [CLEANUP], "low")
        await session.execute(update(Incident).where(Incident.id == incident_id).values(state="RECEIVED"))
        await session.flush()
        with pytest.raises(executor.ExecutionError):
            await executor.execute_plan(session, plan_id)
