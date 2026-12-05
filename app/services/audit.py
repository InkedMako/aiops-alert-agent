"""审计：只追加、不改写，记录"谁、用什么身份、对什么、改了什么、为什么"。

和 ``incident_events`` 的分工：
- ``incident_events`` 记**状态机**发生了什么（from_state → to_state），用于回放；
- ``audit_log`` 记**动作级**留痕（审批、执行、回滚、人工接管、降级），用于追责。

设计文档 6.8 要求 actor 区分 system / model / human，所以这里强制校验，不接受自由字符串
（否则"是谁批准了这次重启"就查不出来了）。
"""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.trace import current_trace_id
from app.models import AuditLog

#: 动作主体：系统自动 / 模型决定 / 人类操作
ACTOR_SYSTEM: Final[str] = "system"
ACTOR_MODEL: Final[str] = "model"
ACTOR_HUMAN: Final[str] = "human"
VALID_ACTORS: Final[frozenset[str]] = frozenset({ACTOR_SYSTEM, ACTOR_MODEL, ACTOR_HUMAN})

#: 需要留痕的动作名（拼错会导致"审计缺口"，所以集中登记）
ACTION_INCIDENT_CREATED: Final[str] = "incident_created"
ACTION_INCIDENT_DEGRADED: Final[str] = "incident_degraded"
ACTION_PLAN_PROPOSED: Final[str] = "plan_proposed"
ACTION_APPROVAL_GRANTED: Final[str] = "approval_granted"
ACTION_APPROVAL_REJECTED: Final[str] = "approval_rejected"
ACTION_EXECUTION_STARTED: Final[str] = "execution_started"
ACTION_EXECUTION_SUCCEEDED: Final[str] = "execution_succeeded"
ACTION_EXECUTION_FAILED: Final[str] = "execution_failed"
ACTION_ROLLBACK_STARTED: Final[str] = "rollback_started"
ACTION_ROLLBACK_FINISHED: Final[str] = "rollback_finished"
ACTION_VERIFY_RESULT: Final[str] = "verify_result"
ACTION_MANUAL_TAKEOVER: Final[str] = "manual_takeover"
ACTION_INCIDENT_REAPED: Final[str] = "incident_reaped"
ACTION_INCIDENT_RESOLVED: Final[str] = "incident_resolved"
ACTION_INCIDENT_ESCALATED: Final[str] = "incident_escalated"
ACTION_INCIDENT_ROLLED_BACK: Final[str] = "incident_rolled_back"
ACTION_NOTIFY_SENT: Final[str] = "notify_sent"


class AuditError(ValueError):
    """审计参数不合法（actor 不在枚举里、action 为空等）。"""


def snapshot(**fields: Any) -> dict[str, Any]:
    """构造 before/after 快照：丢掉 None，保留 0/False/空串这类有意义的假值。"""
    return {k: v for k, v in fields.items() if v is not None}


async def write(
    session: AsyncSession,
    *,
    actor: str,
    action: str,
    object_type: str,
    object_id: Any,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    reason: str | None = None,
    trace_id: str | None = None,
) -> AuditLog:
    """追加一条审计记录（调用方事务提交）。

    ``trace_id`` 省略时取当前上下文——这样端点里设一次，下游所有写入自动归到同一条链上。
    """
    if actor not in VALID_ACTORS:
        raise AuditError(f"actor {actor!r} 不合法，只允许 {sorted(VALID_ACTORS)}")
    if not str(action).strip():
        raise AuditError("action 不能为空")
    if not str(object_type).strip():
        raise AuditError("object_type 不能为空")

    row = AuditLog(
        trace_id=trace_id or current_trace_id(),
        actor=actor,
        action=str(action).strip(),
        object_type=str(object_type).strip(),
        object_id=str(object_id),
        before=before,
        after=after,
        reason=reason,
    )
    session.add(row)
    await session.flush()
    return row


async def history(
    session: AsyncSession,
    *,
    object_type: str | None = None,
    object_id: Any | None = None,
    trace_id: str | None = None,
    limit: int = 200,
) -> list[AuditLog]:
    """按对象或 trace 查审计（时间正序，方便像日志一样读）。"""
    stmt = select(AuditLog)
    if object_type is not None:
        stmt = stmt.where(AuditLog.object_type == object_type)
    if object_id is not None:
        stmt = stmt.where(AuditLog.object_id == str(object_id))
    if trace_id is not None:
        stmt = stmt.where(AuditLog.trace_id == trace_id)
    stmt = stmt.order_by(AuditLog.created_at, AuditLog.id).limit(limit)
    return list((await session.execute(stmt)).scalars())
