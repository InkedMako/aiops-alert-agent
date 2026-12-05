"""工单查询与验证接口（P3）。

验证放在后台跑：默认要连续 2 次、间隔 30s，同步跑会把请求挂 30 秒以上。
调用 `POST /incidents/{id}/verify` 拿 202，然后 `GET /incidents/{id}` 轮询状态。
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, HTTPException, status
from sqlalchemy import select

from app.core.logging import get_logger
from app.db import session_scope
from app.models import Diagnosis, Execution, Incident, Plan
from app.services import verifier

router = APIRouter(prefix="/incidents", tags=["incidents"])
log = get_logger("app.api.incidents")


async def _verify_in_background(incident_id: str) -> None:
    try:
        async with session_scope() as session:
            report = await verifier.verify_incident(session, uuid.UUID(incident_id))
        log.info(
            "background_verify_done",
            incident_id=incident_id,
            state=report.state,
            healthy=report.healthy,
            attempts=len(report.attempts),
        )
    except Exception as exc:
        log.exception("background_verify_failed", incident_id=incident_id, error=str(exc))


@router.get("/{incident_id}")
async def get_incident(incident_id: uuid.UUID) -> dict[str, object]:
    """工单现状：状态、验证汇总、方案与执行概况。"""
    async with session_scope() as session:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="工单不存在")
        diagnosis = (
            (
                await session.execute(
                    select(Diagnosis)
                    .where(Diagnosis.incident_id == incident.id)
                    .order_by(Diagnosis.created_at.desc())
                )
            )
            .scalars()
            .first()
        )
        plan = None
        executions: list[Execution] = []
        if diagnosis is not None:
            plan = (
                (
                    await session.execute(
                        select(Plan).where(Plan.diagnosis_id == diagnosis.id).order_by(Plan.created_at.desc())
                    )
                )
                .scalars()
                .first()
            )
            if plan is not None:
                executions = list(
                    (await session.execute(select(Execution).where(Execution.plan_id == plan.id))).scalars()
                )
        return {
            "incident_id": str(incident.id),
            "title": incident.title,
            "state": incident.state,
            "severity": incident.severity,
            "trace_id": incident.trace_id,
            "resolved_at": incident.resolved_at.isoformat() if incident.resolved_at else None,
            "escalated_reason": incident.escalated_reason,
            "verification": incident.verification,
            "plan": None
            if plan is None
            else {
                "plan_id": str(plan.id),
                "risk_level": plan.risk_level,
                "status": plan.status,
                "actions": len(plan.actions),
            },
            "executions": [
                {"action_index": e.action_index, "status": e.status, "target": e.target}
                for e in sorted(executions, key=lambda e: e.action_index)
            ],
        }


@router.post("/{incident_id}/verify", status_code=status.HTTP_202_ACCEPTED)
async def verify(incident_id: uuid.UUID, background: BackgroundTasks) -> dict[str, object]:
    """触发验证（后台执行）：连续 N 次健康 → RESOLVED，否则 → ESCALATED。"""
    async with session_scope() as session:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="工单不存在")
        if incident.state != "VERIFYING":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"工单状态是 {incident.state}，只有 VERIFYING 才能验证",
            )
        state = incident.state

    background.add_task(_verify_in_background, str(incident_id))
    return {
        "incident_id": str(incident_id),
        "state": state,
        "scheduled": True,
        "note": "验证在后台执行，轮询 GET /incidents/{id} 看结果",
    }
