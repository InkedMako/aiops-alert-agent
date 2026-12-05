"""审计查询接口：按对象或 trace 查"谁、什么时候、做了什么、改前改后"。

`audit_log` 是追加写的（DB 触发器禁止 UPDATE/DELETE），所以这里只提供读。
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.db import session_scope
from app.services import audit

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("")
async def query_audit(
    object_type: str | None = Query(default=None),
    object_id: str | None = Query(default=None),
    trace_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, object]:
    async with session_scope() as session:
        rows = await audit.history(
            session,
            object_type=object_type,
            object_id=object_id,
            trace_id=trace_id,
            limit=limit,
        )
    return {
        "count": len(rows),
        "items": [
            {
                "id": str(row.id),
                "trace_id": row.trace_id,
                "actor": row.actor,
                "action": row.action,
                "object_type": row.object_type,
                "object_id": row.object_id,
                "before": row.before,
                "after": row.after,
                "reason": row.reason,
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ],
    }
