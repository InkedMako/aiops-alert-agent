"""持久化层：工单聚合的读写都在这里，API 与 worker 共用同一套语义。

关键点（对设计文档 6.1 / 6.2 / 6.7 的落地）：
- 去重是**滑动窗口**：查同 ``dedup_key`` 且 ``created_at >= now() - window`` 的非终态工单，
  不是按 ``floor(ts/300)`` 分桶；
- 状态转移走乐观锁：``UPDATE ... WHERE id=? AND version=?``，冲突直接报错而不是静默覆盖；
- 每次转移都追加一条 ``incident_events``（seq 单调），事件是回放与审计的事实来源；
- 判死不复活：终态工单不会再被 update。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Alert,
    Diagnosis,
    Incident,
    IncidentAlert,
    IncidentEvent,
    Plan,
)
from app.services import policy
from app.services.states import STATES, TERMINAL_STATES, target_state

#: 去重时视为"仍可并入"的状态：终态不并入，否则会把已恢复的工单重新拉起来
NON_TERMINAL = tuple(s for s in STATES if s not in TERMINAL_STATES)


class TransitionError(RuntimeError):
    """事件在当前状态下不合法（状态机拒绝）。"""


class VersionConflict(RuntimeError):
    """乐观锁冲突：同一工单被并发修改，调用方应重读后重试。"""


async def find_open_incident(
    session: AsyncSession, dedup_key: str, window_s: int, *, cutoff: datetime | None = None
) -> Incident | None:
    """找窗口内同 key 且未终结的工单（滑动窗口去重）。

    ``cutoff`` 给批量入库用：显式传"本批开始时间"时，只认本批新造的工单，
    历史工单不会被并入（脚本的 ``--fresh`` 走这条路）。
    """
    cutoff = cutoff or datetime.now(UTC) - timedelta(seconds=window_s)
    stmt = (
        select(Incident)
        .where(
            Incident.dedup_key == dedup_key,
            Incident.state.in_(NON_TERMINAL),
            Incident.created_at >= cutoff,
        )
        .order_by(Incident.created_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def find_open_incident_by_service(
    session: AsyncSession,
    service: str,
    window_s: int,
    *,
    cutoff: datetime | None = None,
    family: str | None = None,
) -> Incident | None:
    """时间窗级去重：同服务、**同指标族**、窗口内、未终结的工单。

    指纹级只看得出"完全相同的告警"；同一服务在 5 分钟内还会冒出同族告警
    （磁盘满 → 写盘失败），这些应该挂到同一张工单下。不同族不合并——
    同一台机器的"磁盘满"和"证书过期"是两件事，硬并会掩盖第二类故障。
    """
    cutoff = cutoff or datetime.now(UTC) - timedelta(seconds=window_s)
    candidate = (
        select(IncidentAlert.incident_id)
        .join(Alert, Alert.id == IncidentAlert.alert_id)
        .where(Alert.service == service)
    )
    if family is not None:
        candidate = candidate.where(Alert.family == family)
    candidate_ids = candidate.scalar_subquery()
    stmt = (
        select(Incident)
        .where(
            Incident.id.in_(candidate_ids),
            Incident.state.in_(NON_TERMINAL),
            Incident.created_at >= cutoff,
        )
        .order_by(Incident.created_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def create_incident(
    session: AsyncSession, *, title: str, severity: str, dedup_key: str, trace_id: str | None = None
) -> Incident:
    incident = Incident(
        title=title,
        severity=severity,
        dedup_key=dedup_key,
        state="RECEIVED",
        version=0,
        trace_id=trace_id,
    )
    session.add(incident)
    await session.flush()
    return incident


async def find_open_incident_any_window(session: AsyncSession, dedup_key: str) -> Incident | None:
    """不看时间窗：找同 key 且未终结的工单（并发兜底用）。"""
    stmt = (
        select(Incident)
        .where(Incident.dedup_key == dedup_key, Incident.state.in_(NON_TERMINAL))
        .order_by(Incident.created_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def create_incident_or_get(
    session: AsyncSession,
    *,
    title: str,
    severity: str,
    dedup_key: str,
    trace_id: str | None = None,
) -> tuple[Incident, bool]:
    """建工单；如果同一指纹已经有一张活着的工单（并发写者抢先），返回它并标记 created=False。

    依赖 ``uq_incidents_open_dedup`` 这个部分唯一索引：两个请求同时判断"没有已有工单"时，
    后写的一方拿 IntegrityError，这里把它转成"并入已有工单"，而不是把 500 抛给 Alertmanager。
    """
    try:
        async with session.begin_nested():
            incident = await create_incident(
                session, title=title, severity=severity, dedup_key=dedup_key, trace_id=trace_id
            )
    except IntegrityError:
        existing = await find_open_incident_any_window(session, dedup_key)
        if existing is None:
            raise
        return existing, False
    return incident, True


async def find_active_alert(session: AsyncSession, fingerprint: str, service: str) -> Alert | None:
    """同一指纹且仍在 firing 的告警：用于"重复投递不重复落行"。"""
    stmt = (
        select(Alert)
        .where(
            Alert.fingerprint == fingerprint,
            Alert.service == service,
            Alert.status == "firing",
        )
        .order_by(Alert.created_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def add_alert(
    session: AsyncSession,
    *,
    fingerprint: str,
    service: str,
    alertname: str,
    severity: str,
    labels: dict,
    starts_at,
    raw: dict,
    trace_id: str | None = None,
    family: str | None = None,
) -> Alert:
    alert = Alert(
        fingerprint=fingerprint,
        service=service,
        alertname=alertname,
        family=family,
        severity=severity,
        labels=labels,
        starts_at=starts_at,
        status="firing",
        raw=raw,
        trace_id=trace_id,
    )
    session.add(alert)
    await session.flush()
    return alert


async def link_alert(session: AsyncSession, incident_id, alert_id, relation: str) -> None:
    """关联告警与工单；同一对 (incident, alert) 重复出现时幂等跳过。

    至少一次投递下同一个 alert 可能被合并两次，复合主键会报错，而这不是业务错误。
    """
    stmt = (
        pg_insert(IncidentAlert)
        .values(incident_id=incident_id, alert_id=alert_id, relation=relation)
        .on_conflict_do_nothing(index_elements=["incident_id", "alert_id"])
    )
    await session.execute(stmt)
    await session.flush()


async def next_seq(session: AsyncSession, incident_id) -> int:
    stmt = select(func.coalesce(func.max(IncidentEvent.seq), 0)).where(
        IncidentEvent.incident_id == incident_id
    )
    return int((await session.execute(stmt)).scalar_one()) + 1


#: 事件序号冲突时的重试次数。`(incident_id, seq)` 有唯一约束，两个写者同一瞬间
#: 算出的 max+1 相同就会撞上；重算一次通常就好了，撞满 3 次说明有别的问题。
_SEQ_RETRIES = 3


async def append_event(
    session: AsyncSession,
    *,
    incident_id,
    from_state: str | None,
    to_state: str,
    event: str,
    payload: dict | None = None,
) -> IncidentEvent:
    last_error: Exception | None = None
    for _ in range(_SEQ_RETRIES):
        row = IncidentEvent(
            incident_id=incident_id,
            seq=await next_seq(session, incident_id),
            from_state=from_state,
            to_state=to_state,
            event=event,
            payload=payload or {},
        )
        try:
            # 用 savepoint 包住插入：撞唯一约束只回滚这一行，不影响外层事务里
            # 已经写入的状态变更
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError as exc:
            last_error = exc
            if row in session:
                session.expunge(row)
            continue
        return row
    assert last_error is not None
    raise last_error


async def transition(session: AsyncSession, incident_id, event: str, payload: dict | None = None) -> Incident:
    """按状态机转移一步；乐观锁冲突抛 ``VersionConflict``。"""
    incident = await session.get(Incident, incident_id)
    if incident is None:
        raise TransitionError(f"incident {incident_id} not found")
    to_state = target_state(incident.state, event)
    if to_state is None:
        raise TransitionError(f"event {event!r} not allowed in state {incident.state}")
    # 必须在 UPDATE 之前取：Core update 会把 ORM 对象的属性同步成新值，
    # 之后再读 incident.state 拿到的就是 to_state，事件日志就成了"DEDUPED → DEDUPED"
    from_state = incident.state

    result = await session.execute(
        update(Incident)
        .where(Incident.id == incident_id, Incident.version == incident.version)
        .values(state=to_state, version=incident.version + 1, updated_at=func.now())
    )
    if result.rowcount == 0:
        raise VersionConflict(f"incident {incident_id} version {incident.version} already changed")
    await append_event(
        session,
        incident_id=incident_id,
        from_state=from_state,
        to_state=to_state,
        event=event,
        payload=payload,
    )
    await session.flush()
    await session.refresh(incident)
    return incident


async def save_diagnosis(
    session: AsyncSession,
    *,
    incident_id,
    root_cause: str,
    confidence: float,
    evidence: list[dict],
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int,
    trace_id: str | None = None,
) -> Diagnosis:
    row = Diagnosis(
        incident_id=incident_id,
        root_cause=root_cause,
        confidence=confidence,
        evidence=evidence,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
        trace_id=trace_id,
    )
    session.add(row)
    await session.flush()
    return row


async def save_plan(
    session: AsyncSession,
    *,
    diagnosis_id,
    actions: list[dict],
    risk_level: str,
    trace_id: str | None = None,
) -> Plan:
    row = Plan(
        diagnosis_id=diagnosis_id,
        actions=actions,
        risk_level=risk_level,
        status="draft",
        actions_hash=policy.actions_hash(actions),
        required_approvals=policy.required_approvals(risk_level),
        trace_id=trace_id,
    )
    session.add(row)
    await session.flush()
    return row


async def incident_alerts(session: AsyncSession, incident_id) -> list[Alert]:
    stmt = (
        select(Alert)
        .join(IncidentAlert, IncidentAlert.alert_id == Alert.id)
        .where(IncidentAlert.incident_id == incident_id)
        .order_by(Alert.created_at)
    )
    return list((await session.execute(stmt)).scalars())


async def incidents_alerts(session: AsyncSession, incident_ids: list[uuid.UUID]) -> dict:
    """批量取工单下的告警，供一次请求里多条告警复用同一工单用。"""
    if not incident_ids:
        return {}
    stmt = (
        select(IncidentAlert.incident_id, Alert)
        .join(Alert, Alert.id == IncidentAlert.alert_id)
        .where(IncidentAlert.incident_id.in_(incident_ids))
    )
    out: dict = {}
    for incident_id, alert in (await session.execute(stmt)).all():
        out.setdefault(incident_id, []).append(alert)
    return out
