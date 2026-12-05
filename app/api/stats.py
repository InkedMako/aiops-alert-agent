"""运维统计接口：`GET /stats` 一次返回执行/回滚/审批/验证/状态停留的聚合指标。"""

from __future__ import annotations

from fastapi import APIRouter

from app.db import session_scope
from app.services import stats

router = APIRouter(prefix="/stats", tags=["stats"])


@router.get("")
async def get_stats() -> dict[str, object]:
    async with session_scope() as session:
        return await stats.summary(session)
