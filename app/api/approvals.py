"""审批 API：待审批列表 / 批准 / 驳回 / 超时清理。

身份用 ``X-Actor`` 头（demo 级：不是真鉴权，只是让"谁批的"可查；生产应换成
OIDC/JWT 或 mTLS，并在 users 表里做 RBAC）。
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field

from app.core.logging import get_logger
from app.db import session_scope
from app.services import approvals as svc

router = APIRouter(prefix="/approvals", tags=["approvals"])
log = get_logger("app.api.approvals")


class DecisionBody(BaseModel):
    comment: str | None = Field(default=None, max_length=500)


def _map_error(exc: svc.ApprovalError) -> HTTPException:
    if isinstance(exc, svc.IdentityError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/pending")
async def pending() -> dict[str, object]:
    """待审批列表（工单 + 方案 + 已批票数）。"""
    async with session_scope() as session:
        rows = await svc.pending(session)
    return {"count": len(rows), "items": rows}


@router.post("/{plan_id}/approve")
async def approve(
    plan_id: uuid.UUID,
    body: DecisionBody | None = None,
    x_actor: str = Header(default=""),
) -> dict[str, object]:
    """批准一票；高风险需要 2 票，票数满足才推进执行并返回令牌（只返回一次）。"""
    try:
        async with session_scope() as session:
            outcome = await svc.approve(
                session, plan_id, actor_name=x_actor, comment=(body.comment if body else None)
            )
    except svc.ApprovalError as exc:
        raise _map_error(exc) from exc

    return {
        "plan_id": outcome.plan_id,
        "decision": outcome.decision,
        "approved_count": outcome.approved_count,
        "required": outcome.required,
        "incident_state": outcome.state,
        "token": outcome.token,
        "token_expires_at": outcome.expires_at,
        "note": None if outcome.token else "票数未满，工单仍在等待审批；令牌在满足票数后再签发",
    }


@router.post("/{plan_id}/reject")
async def reject(
    plan_id: uuid.UUID,
    body: DecisionBody | None = None,
    x_actor: str = Header(default=""),
) -> dict[str, object]:
    """驳回一票即终结，工单升级人工。"""
    try:
        async with session_scope() as session:
            outcome = await svc.reject(
                session, plan_id, actor_name=x_actor, comment=(body.comment if body else None)
            )
    except svc.ApprovalError as exc:
        raise _map_error(exc) from exc

    return {
        "plan_id": outcome.plan_id,
        "decision": outcome.decision,
        "incident_state": outcome.state,
    }


@router.post("/expire")
async def expire(x_actor: str = Header(default="")) -> dict[str, object]:
    """清理超时审批（生产由 cron/arq 定时调，这里留手工入口）。"""
    async with session_scope() as session:
        expired = await svc.expire_overdue(session)
    if expired:
        log.warning("approvals_expired", count=len(expired), by=x_actor or "system")
    return {"expired": len(expired), "items": expired}
