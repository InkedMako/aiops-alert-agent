"""审批：把"人可以批准一次动作"变成可以校验的令牌。

设计要点（对应文档 6.6 / 6.7）：

1. **令牌绑整单动作哈希**：`HMAC(secret, plan_id | actions_hash | approver_id | expires_at)`。
   批准后只要有人改了动作，`actions_hash` 就变，旧令牌立刻失效——"批完再改方案"堵死。
2. **双人复核**：`high` 风险需要 2 票（`policy.required_approvals`），中低风险 1 票。
   票数不够时状态仍停在 `AWAITING_APPROVAL`，不提前放行。
3. **超时不自动放行**：到点走 `rejected_or_timeout` → `ESCALATED`，由人或 reaper 触发。
4. **令牌只存哈希**：`approvals.token_hash` 存 sha256，明文只在批准响应里返回一次。
5. **身份来自 users 表**：不做真鉴权（demo），但必须能回答"是谁批的"，所以 actor 必须能在
   `users` 里查到且 `active=true`。
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models import Approval, Diagnosis, Incident, Plan, User
from app.services import audit
from app.services import repository as repo
from app.services.policy import actions_hash, required_approvals

log = get_logger(__name__)


class ApprovalError(RuntimeError):
    """审批被拒绝（状态不对、身份不合法、票数或令牌问题）。"""


class IdentityError(ApprovalError):
    """审批人身份不存在 / 已禁用。"""


@dataclass(slots=True)
class ApprovalOutcome:
    plan_id: str
    decision: str
    approved_count: int
    required: int
    state: str
    token: str | None = None
    expires_at: str | None = None


def _token_payload(plan_id: str, plan_hash: str, approver_id: str, expires_at: datetime) -> str:
    return f"{plan_id}|{plan_hash}|{approver_id}|{int(expires_at.timestamp())}"


def issue_token(plan: Plan, approver_id: uuid.UUID, expires_at: datetime) -> str:
    """签发审批令牌（明文只返回这一次；库里只存哈希）。"""
    secret = get_settings().approval_secret.encode()
    payload = _token_payload(str(plan.id), plan.actions_hash or "", str(approver_id), expires_at)
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


async def check_token(session: AsyncSession, token: str, plan: Plan, *, now: datetime | None = None) -> bool:
    """执行器侧校验：令牌必须存在、没过期、且**当前方案**与批准时的哈希一致。

    只要有人批准后改了动作，`actions_hash(plan.actions)` 就和 `approval.plan_hash` 对不上，
    旧令牌立即失效。
    """
    now = now or datetime.now(UTC)
    digest = hashlib.sha256(token.encode()).hexdigest()
    row = (
        await session.execute(
            select(Approval).where(
                Approval.plan_id == plan.id,
                Approval.token_hash == digest,
                Approval.decision == "approved",
            )
        )
    ).scalar_one_or_none()
    if row is None or row.expires_at is None or row.expires_at <= now:
        return False
    return row.plan_hash == actions_hash(plan.actions)


async def _actor(session: AsyncSession, name: str) -> User:
    if not name:
        raise IdentityError("缺少审批人身份：请带 X-Actor 头")
    user = (
        await session.execute(select(User).where(User.name == name, User.active.is_(True)))
    ).scalar_one_or_none()
    if user is None:
        raise IdentityError(f"审批人 {name!r} 不存在或已禁用")
    return user


async def _plan_and_incident(session: AsyncSession, plan_id: uuid.UUID) -> tuple[Plan, Incident]:
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise ApprovalError(f"方案 {plan_id} 不存在")
    diagnosis = await session.get(Diagnosis, plan.diagnosis_id)
    if diagnosis is None:
        raise ApprovalError(f"方案 {plan_id} 的诊断记录缺失")
    incident = await session.get(Incident, diagnosis.incident_id)
    if incident is None:
        raise ApprovalError(f"方案 {plan_id} 的工单缺失")
    return plan, incident


async def approved_count(session: AsyncSession, plan_id: uuid.UUID) -> int:
    stmt = (
        select(func.count())
        .select_from(Approval)
        .where(Approval.plan_id == plan_id, Approval.decision == "approved")
    )
    return int((await session.execute(stmt)).scalar_one())


async def _backfill(plan: Plan) -> None:
    """兼容历史数据：加列之前落库的方案没有 actions_hash / required_approvals。"""
    if plan.actions_hash is None:
        plan.actions_hash = actions_hash(plan.actions)
        plan.required_approvals = required_approvals(plan.risk_level)


async def approve(
    session: AsyncSession,
    plan_id: uuid.UUID,
    *,
    actor_name: str,
    comment: str | None = None,
) -> ApprovalOutcome:
    """批准一票；达到阈值才推进到 EXECUTING 并签发令牌。"""
    user = await _actor(session, actor_name)
    plan, incident = await _plan_and_incident(session, plan_id)
    await _backfill(plan)

    if incident.state != "AWAITING_APPROVAL":
        raise ApprovalError(f"工单状态是 {incident.state}，不在等待审批")
    if plan.status in ("approved", "rejected"):
        raise ApprovalError(f"方案已经是 {plan.status}，不能重复审批")

    already = (
        await session.execute(
            select(Approval.id).where(
                Approval.plan_id == plan_id,
                Approval.approver_id == user.id,
                Approval.decision == "approved",
            )
        )
    ).first()
    if already is not None:
        raise ApprovalError(f"{actor_name} 已经批过这一单，不能重复投票")

    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=get_settings().token_ttl_s)
    token = issue_token(plan, user.id, expires_at)

    session.add(
        Approval(
            plan_id=plan_id,
            approver_id=user.id,
            decision="approved",
            comment=comment,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            plan_hash=plan.actions_hash,
            expires_at=expires_at,
        )
    )
    await session.flush()

    count = await approved_count(session, plan_id)
    required = plan.required_approvals or 1
    outcome = ApprovalOutcome(
        plan_id=str(plan_id),
        decision="approved",
        approved_count=count,
        required=required,
        state=incident.state,
    )

    await audit.write(
        session,
        actor=audit.ACTOR_HUMAN,
        action=audit.ACTION_APPROVAL_GRANTED,
        object_type="plan",
        object_id=plan_id,
        after=audit.snapshot(
            approver=actor_name,
            approved_count=count,
            required=required,
            actions_hash=(plan.actions_hash or "")[:12],
        ),
        reason=comment or "审批通过",
        # 审批动作要挂回工单的 trace，否则事后按 trace 串不出"谁批的"
        trace_id=incident.trace_id,
    )

    if count < required:
        # 票数不够：状态不动，等人继续签
        log.info("approval_partial", plan_id=str(plan_id), count=count, required=required)
        return outcome

    plan.status = "approved"
    await repo.transition(
        session,
        incident.id,
        "approved",
        payload={"plan_id": str(plan_id), "approver": actor_name, "approved_count": count},
    )
    outcome.state = incident.state
    outcome.token = token
    outcome.expires_at = expires_at.isoformat()
    log.info("approval_granted", plan_id=str(plan_id), count=count, required=required)
    return outcome


async def reject(
    session: AsyncSession,
    plan_id: uuid.UUID,
    *,
    actor_name: str,
    comment: str | None = None,
) -> ApprovalOutcome:
    """驳回一票即终结：工单升级人工，方案标记 rejected。"""
    user = await _actor(session, actor_name)
    plan, incident = await _plan_and_incident(session, plan_id)
    if incident.state != "AWAITING_APPROVAL":
        raise ApprovalError(f"工单状态是 {incident.state}，不在等待审批")

    session.add(
        Approval(
            plan_id=plan_id,
            approver_id=user.id,
            decision="rejected",
            comment=comment,
        )
    )
    await session.flush()
    plan.status = "rejected"
    await repo.transition(
        session,
        incident.id,
        "rejected_or_timeout",
        payload={"plan_id": str(plan_id), "approver": actor_name, "comment": comment},
    )
    await audit.write(
        session,
        actor=audit.ACTOR_HUMAN,
        action=audit.ACTION_APPROVAL_REJECTED,
        object_type="plan",
        object_id=plan_id,
        after=audit.snapshot(approver=actor_name, decision="rejected"),
        reason=comment or "审批驳回",
        trace_id=incident.trace_id,
    )
    log.info("approval_rejected", plan_id=str(plan_id), approver=actor_name)
    return ApprovalOutcome(
        plan_id=str(plan_id),
        decision="rejected",
        approved_count=await approved_count(session, plan_id),
        required=plan.required_approvals or 1,
        state=incident.state,
    )


async def expire_overdue(
    session: AsyncSession, *, now: datetime | None = None, limit: int = 200
) -> list[dict]:
    """审批超时：到点未处理 → ESCALATED，不自动放行。"""
    settings = get_settings()
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=settings.approval_timeout_s)
    stmt = (
        select(Incident)
        .where(Incident.state == "AWAITING_APPROVAL", Incident.updated_at < cutoff)
        .limit(limit)
    )
    expired: list[dict] = []
    for incident in (await session.execute(stmt)).scalars():
        plans = (
            (
                await session.execute(
                    select(Plan)
                    .join(Diagnosis, Diagnosis.id == Plan.diagnosis_id)
                    .where(Diagnosis.incident_id == incident.id, Plan.status == "draft")
                )
            )
            .scalars()
            .all()
        )
        for plan in plans:
            plan.status = "expired"
            await session.flush()
        await repo.transition(
            session,
            incident.id,
            "rejected_or_timeout",
            payload={"reason": "approval_timeout", "timeout_s": settings.approval_timeout_s},
        )
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_APPROVAL_REJECTED,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(state="ESCALATED", reason="approval_timeout"),
            reason=f"审批超过 {settings.approval_timeout_s}s 未处理，升级人工（不自动放行）",
            trace_id=incident.trace_id,
        )
        expired.append({"incident_id": str(incident.id), "state": "ESCALATED"})
    return expired


async def pending(session: AsyncSession, limit: int = 100) -> list[dict[str, Any]]:
    """待审批列表：工单 + 方案 + 已有票数，给审批页用。"""
    stmt = (
        select(Incident, Plan)
        .join(Diagnosis, Diagnosis.incident_id == Incident.id)
        .join(Plan, Plan.diagnosis_id == Diagnosis.id)
        .where(Incident.state == "AWAITING_APPROVAL", Plan.status == "draft")
        .order_by(Incident.created_at)
        .limit(limit)
    )
    rows: list[dict[str, Any]] = []
    for incident, plan in (await session.execute(stmt)).all():
        rows.append(
            {
                "incident_id": str(incident.id),
                "title": incident.title,
                "state": incident.state,
                "plan_id": str(plan.id),
                "risk_level": plan.risk_level,
                "actions": plan.actions,
                "actions_hash": plan.actions_hash,
                "approved": await approved_count(session, plan.id),
                "required": plan.required_approvals or 1,
                "trace_id": incident.trace_id,
            }
        )
    return rows
