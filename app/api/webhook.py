"""告警接入：鉴权 → schema 校验 → 落库 + 去重聚工单 → 后台诊断。

投递语义是"至少一次"：同一批告警重复推送不会生成重复工单（指纹 + 滑动窗口去重），
诊断任务也做幂等（已在 PROPOSED 及之后的工单不会被重新诊断）。
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.metrics import WEBHOOK_ALERTS
from app.core.trace import new_trace_id, set_trace_id
from app.db import session_scope
from app.models import Alert, Incident, IncidentAlert
from app.services import repository as repo
from app.services.dedup import alert_fingerprint
from app.services.pipeline import ingest_alerts, run_incident
from app.services.states import target_state

router = APIRouter(prefix="/webhook", tags=["webhook"])
log = get_logger("app.api.webhook")
settings = get_settings()


class AlertmanagerAlert(BaseModel):
    status: str = "firing"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None
    endsAt: str | None = None
    fingerprint: str | None = None


class AlertmanagerPayload(BaseModel):
    version: str = "4"
    status: str = "firing"
    receiver: str | None = None
    groupKey: str | None = None
    alerts: list[AlertmanagerAlert]


def _check_token(authorization: str) -> None:
    expected = f"Bearer {settings.webhook_token}"
    # 常量时间比较：避免逐字节比较带来的时序差异
    if not secrets.compare_digest(authorization.encode(), expected.encode()):
        WEBHOOK_ALERTS.labels(result="rejected").inc()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid webhook token")


def _as_ingest_dicts(payload: AlertmanagerPayload) -> list[dict]:
    items: list[dict] = []
    for alert in payload.alerts:
        labels = dict(alert.labels)
        items.append(
            {
                "labels": labels,
                "alertname": labels.get("alertname", "UnknownAlert"),
                "service": labels.get("service") or labels.get("job") or "unknown",
                "severity": labels.get("severity", "warning"),
                "startsAt": alert.startsAt,
                "status": alert.status,
            }
        )
    return items


async def _diagnose_all(incident_ids: list[str], trace_id: str) -> None:
    """后台任务：每个新工单跑一次诊断。失败只记日志——工单状态机已落到 DEGRADED。"""
    for incident_id in incident_ids:
        try:
            async with session_scope() as session:
                result = await run_incident(session, uuid.UUID(incident_id), trace_id)
            log.info(
                "background_diagnose_done",
                incident_id=incident_id,
                trace_id=trace_id,
                state=result.get("state"),
                skipped=result.get("skipped"),
            )
        except Exception as exc:
            log.exception(
                "background_diagnose_failed",
                incident_id=incident_id,
                trace_id=trace_id,
                error=str(exc),
            )


def _parse_ts(value: str | None) -> datetime | None:
    """解析 Alertmanager 的 endsAt；解析失败返回 None（由调用方回退到 now）。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _resolve_alerts(session, payload: AlertmanagerPayload) -> list[Alert]:
    """把恢复通知匹配到库里的 firing 告警，回填 ends_at。

    优先用 Alertmanager 给的 `endsAt`（真实恢复时刻），没有才回退到服务器当前时间——
    用 now 覆盖会让一次延迟投递的恢复通知把恢复时间记错。
    """
    resolved: list[Alert] = []
    now = datetime.now(UTC)
    for alert in payload.alerts:
        labels = dict(alert.labels)
        name = labels.get("alertname", "")
        service = labels.get("service") or labels.get("job") or ""
        ended_at = _parse_ts(alert.endsAt) or now
        stmt = select(Alert).where(Alert.fingerprint == alert_fingerprint(labels, name or None))
        stmt = stmt.where(Alert.status == "firing")
        if service:
            stmt = stmt.where(Alert.service == service)
        for row in (await session.execute(stmt)).scalars():
            row.status = "resolved"
            row.ends_at = ended_at
            resolved.append(row)
    await session.flush()
    return resolved


async def _close_fully_recovered(session, alert_ids: list, trace_id: str) -> list[dict]:
    """工单下所有告警都恢复时才推进 RESOLVED（有执行动作时还应过 verify，D5+）。"""
    if not alert_ids:
        return []
    incident_ids = {
        row.incident_id
        for row in (
            await session.execute(select(IncidentAlert).where(IncidentAlert.alert_id.in_(alert_ids)))
        ).scalars()
    }
    closed: list[dict] = []
    for incident_id in incident_ids:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            continue
        still_firing = (
            await session.execute(
                select(Alert.id)
                .join(IncidentAlert, IncidentAlert.alert_id == Alert.id)
                .where(IncidentAlert.incident_id == incident_id, Alert.status == "firing")
            )
        ).first()
        if still_firing is not None:
            continue
        if target_state(incident.state, "alerts_resolved") is None:
            continue
        await repo.transition(
            session,
            incident_id,
            "alerts_resolved",
            payload={"trace_id": trace_id, "reason": "关联告警全部恢复"},
        )
        closed.append({"incident_id": str(incident_id), "state": "RESOLVED"})
    return closed


@router.post("/alertmanager", status_code=status.HTTP_202_ACCEPTED)
async def alertmanager_webhook(
    payload: AlertmanagerPayload,
    background: BackgroundTasks,
    authorization: str = Header(default=""),
    x_trace_id: str = Header(default=""),
) -> dict[str, object]:
    _check_token(authorization)
    trace_id = x_trace_id or new_trace_id()
    # 之后所有日志/审计/后台诊断都用这个 trace（contextvar 会跟着 BackgroundTasks 走）
    set_trace_id(trace_id)

    keys = [alert_fingerprint(a.labels) for a in payload.alerts]
    log.info(
        "alertmanager_received",
        trace_id=trace_id,
        group_key=payload.groupKey,
        status=payload.status,
        alerts=len(payload.alerts),
        unique_keys=len(set(keys)),
    )

    decisions: list[dict] = []
    new_incidents: list[str] = []
    resolved: list[dict] = []

    async with session_scope() as session:
        is_recovery = payload.status == "resolved" or all(a.status == "resolved" for a in payload.alerts)
        if is_recovery:
            restored = await _resolve_alerts(session, payload)
            resolved = await _close_fully_recovered(session, [a.id for a in restored], trace_id)
        else:
            decisions = await ingest_alerts(session, _as_ingest_dicts(payload), trace_id)
            new_incidents = [d["incident_id"] for d in decisions if d["action"] == "create"]

    if new_incidents:
        background.add_task(_diagnose_all, new_incidents, trace_id)

    WEBHOOK_ALERTS.labels(result="accepted").inc(len(payload.alerts))
    return {
        "accepted": len(payload.alerts),
        "unique_keys": len(set(keys)),
        "trace_id": trace_id,
        "status": "queued",
        "decisions": decisions,
        "diagnose_queued": new_incidents,
        "resolved": resolved,
    }
