"""执行 API：把已批准的方案真正跑起来（P2）。

安全约束都在执行器里：状态必须是 `PROPOSED`（低风险）或 `EXECUTING`（已审批），
中高风险必须有有效令牌，令牌与当前方案哈希绑定。
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field

from app.core.logging import get_logger
from app.db import session_scope
from app.services import executor

router = APIRouter(prefix="/plans", tags=["execution"])
log = get_logger("app.api.plans")


class ExecuteBody(BaseModel):
    token: str | None = Field(default=None, description="审批令牌（中高风险必填）")
    attempt_no: int = Field(default=1, ge=1, le=10, description="人工重试时 +1，改变幂等键")


@router.post("/{plan_id}/execute")
async def execute(
    plan_id: uuid.UUID,
    body: ExecuteBody | None = None,
    x_trace_id: str = Header(default=""),
    x_actor: str = Header(default=""),
) -> dict[str, object]:
    """执行方案：逐动作落 executions，成功进 VERIFYING，失败按快照回滚。"""
    payload = body or ExecuteBody()
    try:
        async with session_scope() as session:
            report = await executor.execute_plan(
                session,
                plan_id,
                token=payload.token,
                attempt_no=payload.attempt_no,
                trace_id=x_trace_id or None,
            )
    except executor.TokenInvalid as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except executor.ExecutionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    log.info(
        "plan_executed",
        plan_id=str(plan_id),
        state=report.state,
        executed=len(report.executed),
        failed=len(report.failed),
        rolled_back=len(report.rolled_back),
        by=x_actor or "system",
    )
    return report.as_dict()
