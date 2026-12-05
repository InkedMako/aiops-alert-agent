"""统计：把库里已有的执行/回滚/审批/验证/状态数据算成指标。

为什么单独一层：指标口径必须集中，否则"回滚成功率"在不同地方会有三种算法。
这里全部从数据库聚合，不依赖内存状态——进程重启后数字不会归零。

口径（写进 docstring，便于复盘和追问）：
- **回滚成功率** = `executions.result.rollback = ok` 的条数 / (`ok + failed`) 的条数。
  不可回滚的动作（`unrecoverable`）不进分母——它们压根没有回滚动作可做。
- **执行失败率** = `status=failed` / 全部执行行。
- **验证通过率** = `verification.healthy=true` 的工单 / 有 verification 记录的工单。
- **状态停留时长** = 每条 incident 相邻两个事件的时间差，按"离开的那个状态"归档。
- **审批时长** = 进入 AWAITING_APPROVAL 的事件 → 进入 EXECUTING/ESCALATED 的事件之间的秒数。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: 状态停留统计用的 SQL：对每个工单按 seq 排序，取相邻事件的时间差
_DWELL_SQL = text(
    """
    WITH ordered AS (
        SELECT incident_id, to_state, created_at,
               lag(to_state) OVER (PARTITION BY incident_id ORDER BY seq) AS prev_state,
               lag(created_at) OVER (PARTITION BY incident_id ORDER BY seq) AS prev_at
        FROM incident_events
    )
    SELECT prev_state AS state,
           count(*) AS samples,
           avg(extract(epoch FROM (created_at - prev_at))) AS avg_s,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM (created_at - prev_at))) AS p50_s,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM (created_at - prev_at))) AS p95_s
    FROM ordered
    WHERE prev_state IS NOT NULL AND prev_at IS NOT NULL
    GROUP BY prev_state
    ORDER BY samples DESC
    """
)

_APPROVAL_SQL = text(
    """
    WITH enter AS (
        SELECT incident_id, created_at AS entered_at
        FROM incident_events WHERE event = 'risk_medium_or_high'
    ), leave AS (
        SELECT incident_id, min(created_at) AS left_at
        FROM incident_events WHERE event IN ('approved', 'rejected_or_timeout')
        GROUP BY incident_id
    )
    SELECT count(*) AS samples,
           avg(extract(epoch FROM (leave.left_at - enter.entered_at))) AS avg_s,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM (leave.left_at - enter.entered_at))) AS p50_s,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM (leave.left_at - enter.entered_at))) AS p95_s
    FROM enter JOIN leave USING (incident_id)
    WHERE leave.left_at >= enter.entered_at
    """
)

_EXECUTION_SQL = text(
    """
    SELECT status, count(*) FROM executions GROUP BY status
    """
)

_ROLLBACK_SQL = text(
    """
    SELECT coalesce(result->>'rollback', 'none') AS outcome, count(*)
    FROM executions GROUP BY 1
    """
)

_VERIFICATION_SQL = text(
    """
    SELECT coalesce((verification->>'healthy')::boolean, null) AS healthy, count(*)
    FROM incidents WHERE verification IS NOT NULL GROUP BY 1
    """
)

_APPROVAL_DECISION_SQL = text(
    """
    SELECT decision, count(*) FROM approvals GROUP BY decision
    """
)


def _r(value: Any, digits: int = 2) -> float | None:
    return None if value is None else round(float(value), digits)


async def execution_stats(session: AsyncSession) -> dict[str, Any]:
    rows = dict((await session.execute(_EXECUTION_SQL)).all())
    total = sum(rows.values())
    failed = int(rows.get("failed", 0))
    return {
        "total": total,
        "by_status": {str(k): int(v) for k, v in rows.items()},
        "failure_rate": _r(failed / total) if total else None,
    }


async def rollback_stats(session: AsyncSession) -> dict[str, Any]:
    rows = dict((await session.execute(_ROLLBACK_SQL)).all())
    ok = int(rows.get("ok", 0))
    failed = int(rows.get("failed", 0))
    denominator = ok + failed
    return {
        "attempted": denominator,
        "succeeded": ok,
        "failed": failed,
        "unrecoverable": int(rows.get("unrecoverable", 0)),
        "success_rate": _r(ok / denominator) if denominator else None,
    }


async def approval_stats(session: AsyncSession) -> dict[str, Any]:
    decisions = {str(k): int(v) for k, v in (await session.execute(_APPROVAL_DECISION_SQL)).all()}
    timing = (await session.execute(_APPROVAL_SQL)).one()
    return {
        "decisions": decisions,
        "latency": {
            "samples": int(timing.samples or 0),
            "avg_s": _r(timing.avg_s),
            "p50_s": _r(timing.p50_s),
            "p95_s": _r(timing.p95_s),
        },
    }


async def verification_stats(session: AsyncSession) -> dict[str, Any]:
    rows = {k: int(v) for k, v in (await session.execute(_VERIFICATION_SQL)).all()}
    total = sum(rows.values())
    healthy = rows.get(True, 0)
    return {
        "verified_incidents": total,
        "healthy": healthy,
        "unhealthy": rows.get(False, 0),
        "pass_rate": _r(healthy / total) if total else None,
    }


async def state_dwell(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (await session.execute(_DWELL_SQL)).all()
    return [
        {
            "state": str(row.state),
            "samples": int(row.samples),
            "avg_s": _r(row.avg_s),
            "p50_s": _r(row.p50_s),
            "p95_s": _r(row.p95_s),
        }
        for row in rows
    ]


async def summary(session: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """一次性聚合所有指标，供 `GET /stats` 与 `scripts/stats.py` 使用。"""
    return {
        "generated_at": (now or datetime.now()).isoformat(),
        "executions": await execution_stats(session),
        "rollback": await rollback_stats(session),
        "approval": await approval_stats(session),
        "verification": await verification_stats(session),
        "state_dwell": await state_dwell(session),
    }
