"""僵尸工单回收：卡在"进行中"状态太久没人推进的工单，必须有人收尾。

为什么需要：状态机里的 ``DIAGNOSING`` / ``EXECUTING`` / ``VERIFYING`` / ``ROLLING_BACK``
都是"等某个异步动作完成"的状态。进程被 kill、模型调用挂死、后台任务丢失时，工单会永远
停在那里——没有 reaper，它既不会被处理也不会被人看见，等于静默丢单。

回收策略（与状态机对齐，不新增事件）：
- ``DIAGNOSING`` 超时 → 走 ``model_timeout/invalid_output`` → **DEGRADED**（可人工重试诊断）；
- ``EXECUTING`` / ``VERIFYING`` / ``ROLLING_BACK`` 超时 → 走 ``manual_takeover`` → **ESCALATED**
  （执行链路半途中断，必须人来判断现场状态，系统不自动重试）。

两种情况都写 ``audit_log``（actor=system），reason 里带停留时长，便于追责"为什么没人管"。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models import Incident
from app.services import audit
from app.services import repository as repo
from app.services.states import STATES

log = get_logger(__name__)

#: 这些状态在等外部动作，超过阈值就是僵尸
REAPABLE_STATES: tuple[str, ...] = ("DIAGNOSING", "EXECUTING", "VERIFYING", "ROLLING_BACK")

#: 默认阈值：15 分钟。诊断有 2 次重试、执行/验证也都有超时，正常不会这么久
DEFAULT_STALE_AFTER_S = 900


@dataclass(slots=True)
class Reaped:
    incident_id: str
    from_state: str
    to_state: str
    event: str
    age_s: int


def _age_s(updated_at: datetime | None, now: datetime) -> int:
    if updated_at is None:
        return 0
    return max(0, int((now - updated_at).total_seconds()))


async def find_stale(
    session: AsyncSession,
    *,
    stale_after_s: int = DEFAULT_STALE_AFTER_S,
    now: datetime | None = None,
    limit: int = 200,
    incident_ids: list[uuid.UUID] | None = None,
) -> list[Incident]:
    """找出停留时间超过阈值的工单（只读，不改状态）。

    ``incident_ids`` 用于测试/定向回收：不给就扫全表（生产行为），给了就只看这些工单。
    测试必须传它，否则会误伤库里真实的进行中工单。
    """
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=stale_after_s)
    stmt = select(Incident).where(Incident.state.in_(REAPABLE_STATES), Incident.updated_at < cutoff)
    if incident_ids is not None:
        stmt = stmt.where(Incident.id.in_(incident_ids))
    stmt = stmt.order_by(Incident.updated_at).limit(limit)
    return list((await session.execute(stmt)).scalars())


async def reap_stale(
    session: AsyncSession,
    *,
    stale_after_s: int = DEFAULT_STALE_AFTER_S,
    now: datetime | None = None,
    limit: int = 200,
    dry_run: bool = False,
    incident_ids: list[uuid.UUID] | None = None,
) -> list[Reaped]:
    """把僵尸工单推进到 DEGRADED / ESCALATED；``dry_run`` 只返回计划、不写库。"""
    now = now or datetime.now(UTC)
    stale = await find_stale(
        session, stale_after_s=stale_after_s, now=now, limit=limit, incident_ids=incident_ids
    )
    done: list[Reaped] = []
    for incident in stale:
        age = _age_s(incident.updated_at, now)
        if incident.state == "DIAGNOSING":
            event, target = "model_timeout/invalid_output", "DEGRADED"
        else:
            event, target = "manual_takeover", "ESCALATED"
        # 防御：转移表以后若改了，这里不能写进一个不存在的状态
        assert target in STATES
        done.append(
            Reaped(
                incident_id=str(incident.id),
                from_state=incident.state,
                to_state=target,
                event=event,
                age_s=age,
            )
        )
        if dry_run:
            continue
        from_state = incident.state
        try:
            await repo.transition(session, incident.id, event, {"reason": "reaper", "age_s": age})
        except (repo.VersionConflict, repo.TransitionError) as exc:
            # 并发下可能被别的写者推进了，跳过即可，不算错误
            log.info("reap_skipped", incident_id=str(incident.id), reason=str(exc))
            done.pop()
            continue
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_INCIDENT_DEGRADED if target == "DEGRADED" else audit.ACTION_INCIDENT_REAPED,
            object_type="incident",
            object_id=incident.id,
            before=audit.snapshot(state=from_state),
            after=audit.snapshot(state=target),
            reason=f"停留 {age}s 未推进（阈值 {stale_after_s}s），由 reaper 收尾",
        )
        log.warning(
            "reaped",
            incident_id=str(incident.id),
            from_state=from_state,
            to_state=target,
            age_s=age,
        )
    return done
