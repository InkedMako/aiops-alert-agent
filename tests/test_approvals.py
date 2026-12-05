"""审批流程测试：票数门槛、令牌绑定动作、驳回、超时、身份。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.db import session_scope
from app.models import Approval, AuditLog, Incident, Plan, User
from app.services import approvals as svc
from app.services import audit
from app.services import repository as repo
from app.services.policy import actions_hash, required_approvals

MEDIUM_ACTIONS = [{"tool": "clear_disk", "target": "db-01", "params": {}, "risk": "medium"}]
HIGH_ACTIONS = [
    {"tool": "cleanup_logs", "target": "db-01", "params": {}, "risk": "low"},
    {"tool": "restart_service", "target": "postgres", "params": {}, "risk": "high"},
]


async def _awaiting_plan(
    session, actions: list[dict], risk: str, *, trace_id: str | None = None
) -> tuple[uuid.UUID, uuid.UUID]:
    """造一张停在 AWAITING_APPROVAL 的工单 + 方案。"""
    incident = await repo.create_incident(
        session,
        title="IT-审批测试",
        severity="critical",
        dedup_key=f"it-{uuid.uuid4().hex[:8]}",
        trace_id=trace_id,
    )
    await repo.transition(session, incident.id, "alert_received")
    await repo.transition(session, incident.id, "dedup_done")
    diagnosis = await repo.save_diagnosis(
        session,
        incident_id=incident.id,
        root_cause="测试根因",
        confidence=0.8,
        evidence=[{"id": "ev-test"}],
        model="test",
        prompt_tokens=1,
        completion_tokens=1,
        latency_ms=1,
    )
    await repo.transition(session, incident.id, "diagnosis_ok")
    if risk in ("medium", "high"):
        await repo.transition(session, incident.id, "risk_medium_or_high")
    plan = await repo.save_plan(session, diagnosis_id=diagnosis.id, actions=actions, risk_level=risk)
    return incident.id, plan.id


@pytest.fixture
async def users(db_required):
    async with session_scope() as session:
        for name, role in (("t_alice", "oncall"), ("t_carol", "manager"), ("t_off", "sre")):
            exists = (await session.execute(select(User).where(User.name == name))).scalar_one_or_none()
            if exists is None:
                session.add(User(name=name, role=role, active=name != "t_off"))
            else:
                exists.active = name != "t_off"
    return {"oncall": "t_alice", "manager": "t_carol", "inactive": "t_off"}


def test_actions_hash_binds_semantics_not_risk():
    assert actions_hash(HIGH_ACTIONS) == actions_hash([dict(a) for a in HIGH_ACTIONS])
    changed = [dict(HIGH_ACTIONS[0], target="db-02"), HIGH_ACTIONS[1]]
    assert actions_hash(changed) != actions_hash(HIGH_ACTIONS)
    risk_changed = [dict(HIGH_ACTIONS[0], risk="high"), HIGH_ACTIONS[1]]
    assert actions_hash(risk_changed) == actions_hash(HIGH_ACTIONS)


def test_required_approvals_by_risk():
    assert required_approvals("low") == 1
    assert required_approvals("medium") == 1
    assert required_approvals("high") == 2


async def test_high_risk_needs_two_votes_then_issues_token(db_required, users):
    async with session_scope() as session:
        _, plan_id = await _awaiting_plan(session, HIGH_ACTIONS, "high")
        first = await svc.approve(session, plan_id, actor_name=users["oncall"], comment="清日志没问题")
        assert first.approved_count == 1 and first.required == 2
        assert first.token is None, "票数不够时不能签发令牌"
        assert first.state == "AWAITING_APPROVAL"

        second = await svc.approve(session, plan_id, actor_name=users["manager"], comment="同意重启")
        assert second.approved_count == 2 and second.required == 2
        assert second.token, "票数满足后应签发令牌"
        assert second.state == "EXECUTING"

        plan = await session.get(Plan, plan_id)
        token = second.token
        assert plan.status == "approved"
        assert await svc.check_token(session, token, plan)

    async with session_scope() as session:
        rows = (await session.execute(select(Approval).where(Approval.plan_id == plan_id))).scalars().all()
        assert {r.decision for r in rows} == {"approved"}
        assert all(r.plan_hash for r in rows)


async def test_duplicate_vote_is_rejected(db_required, users):
    async with session_scope() as session:
        _, plan_id = await _awaiting_plan(session, HIGH_ACTIONS, "high")
        await svc.approve(session, plan_id, actor_name=users["oncall"])
        with pytest.raises(svc.ApprovalError, match="已经批过"):
            await svc.approve(session, plan_id, actor_name=users["oncall"])


async def test_token_invalidated_by_action_change(db_required, users):
    async with session_scope() as session:
        _, plan_id = await _awaiting_plan(session, MEDIUM_ACTIONS, "medium")
        outcome = await svc.approve(session, plan_id, actor_name=users["oncall"])
        plan = await session.get(Plan, plan_id)
        assert outcome.token and await svc.check_token(session, outcome.token, plan)

        # 批准后偷偷改动作 → 令牌与当前方案哈希对不上
        plan.actions = [{"tool": "restart_service", "target": "db-01", "params": {}, "risk": "high"}]
        await session.flush()
        assert not await svc.check_token(session, outcome.token, plan)


async def test_token_expires(db_required, users):
    async with session_scope() as session:
        _, plan_id = await _awaiting_plan(session, MEDIUM_ACTIONS, "medium")
        outcome = await svc.approve(session, plan_id, actor_name=users["oncall"])
        plan = await session.get(Plan, plan_id)
        later = datetime.now(UTC) + timedelta(seconds=3600)
        assert not await svc.check_token(session, outcome.token, plan, now=later)


async def test_reject_escalates(db_required, users):
    async with session_scope() as session:
        incident_id, plan_id = await _awaiting_plan(session, HIGH_ACTIONS, "high")
        outcome = await svc.reject(session, plan_id, actor_name=users["oncall"], comment="风险太高")
        assert outcome.state == "ESCALATED"

    async with session_scope() as session:
        assert (await session.get(Incident, incident_id)).state == "ESCALATED"
        assert (await session.get(Plan, plan_id)).status == "rejected"


async def test_timeout_escalates_without_auto_approval(db_required):
    async with session_scope() as session:
        incident_id, plan_id = await _awaiting_plan(session, HIGH_ACTIONS, "high")
        old = datetime.now(UTC) - timedelta(seconds=99999)
        await session.execute(update(Incident).where(Incident.id == incident_id).values(updated_at=old))
        await session.flush()
        expired = await svc.expire_overdue(session)
        assert any(item["incident_id"] == str(incident_id) for item in expired)

    async with session_scope() as session:
        incident = await session.get(Incident, incident_id)
        plan = await session.get(Plan, plan_id)
        assert incident.state == "ESCALATED"
        assert plan.status == "expired", "超时不能变成 approved"


async def test_unknown_and_inactive_actor_rejected(db_required, users):
    async with session_scope() as session:
        _, plan_id = await _awaiting_plan(session, MEDIUM_ACTIONS, "medium")
        with pytest.raises(svc.IdentityError):
            await svc.approve(session, plan_id, actor_name="nobody")
        with pytest.raises(svc.IdentityError):
            await svc.approve(session, plan_id, actor_name=users["inactive"])


async def test_approval_audit_carries_incident_trace(db_required, users):
    """审批留痕必须挂回工单的 trace，否则事后串不起来"谁批的"。"""
    trace = f"t-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        _, plan_id = await _awaiting_plan(session, MEDIUM_ACTIONS, "medium", trace_id=trace)
        await svc.approve(session, plan_id, actor_name=users["oncall"])

    async with session_scope() as session:
        rows = (await session.execute(select(AuditLog).where(AuditLog.trace_id == trace))).scalars().all()
    assert any(r.action == audit.ACTION_APPROVAL_GRANTED and r.actor == "human" for r in rows)
    assert all(r.object_id for r in rows)


async def test_pending_lists_plan_with_votes(db_required, users):
    async with session_scope() as session:
        incident_id, plan_id = await _awaiting_plan(session, HIGH_ACTIONS, "high")
        await svc.approve(session, plan_id, actor_name=users["oncall"])
        rows = await svc.pending(session)

    hit = [r for r in rows if r["plan_id"] == str(plan_id)]
    assert hit and hit[0]["approved"] == 1 and hit[0]["required"] == 2
    assert hit[0]["incident_id"] == str(incident_id)
    assert hit[0]["risk_level"] == "high"
