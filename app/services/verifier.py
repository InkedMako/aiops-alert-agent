"""验证器（设计文档 6.7）：执行完必须连续 N 次健康才算恢复。

规则：
- 只在 `VERIFYING` 状态可验证；
- 连续 `verify_attempts` 次（默认 2）、每次间隔 `verify_interval_s`（默认 30s）都健康 → `RESOLVED`；
- 任何一次不健康 → `ESCALATED`，**不自动重试执行**（重试由人决定，且必须走新的 attempt）；
- 每次尝试都写 `audit_log`（actor=system, action=verify_result），最后把汇总写回
  `incidents.verification`，复盘时能直接看到"抽了几次、哪次挂的"。

"健康"判定现在落在 `tools.verify_health`（mock 返回 healthy），换真实实现只改工具层。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models import Incident
from app.services import audit, notify, tools
from app.services import repository as repo

log = get_logger("app.services.verifier")

#: 默认检查项；真实环境可以按服务类型配置（http/tcp/数据库连接/队列积压）
DEFAULT_CHECKS: list[str] = ["http", "tcp"]


class VerificationError(RuntimeError):
    """不能验证（状态不对、没有关联告警）。"""


@dataclass(slots=True)
class VerificationAttempt:
    attempt: int
    healthy: bool
    latency_ms: int
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "healthy": self.healthy,
            "latency_ms": self.latency_ms,
            "detail": self.detail,
        }


@dataclass(slots=True)
class VerificationReport:
    incident_id: str
    service: str | None
    state: str
    healthy: bool
    attempts: list[VerificationAttempt] = field(default_factory=list)
    resolved_at: str | None = None
    escalated_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "incident_id": self.incident_id,
            "service": self.service,
            "state": self.state,
            "healthy": self.healthy,
            "attempts": [a.as_dict() for a in self.attempts],
            "resolved_at": self.resolved_at,
            "escalated_reason": self.escalated_reason,
        }


async def verify_incident(
    session: AsyncSession,
    incident_id: uuid.UUID,
    *,
    attempts: int | None = None,
    interval_s: float | None = None,
    trace_id: str | None = None,
    checks: list[str] | None = None,
) -> VerificationReport:
    """连续检查健康；连续通过 → RESOLVED，任一失败 → ESCALATED。

    ``attempts`` / ``interval_s`` 只给测试和手工联调覆盖（生产用配置值）。
    """
    settings = get_settings()
    incident = await session.get(Incident, incident_id)
    if incident is None:
        raise VerificationError(f"工单 {incident_id} 不存在")
    if incident.state != "VERIFYING":
        raise VerificationError(f"工单状态是 {incident.state}，只有 VERIFYING 才能验证")

    alerts = await repo.incident_alerts(session, incident.id)
    if not alerts:
        raise VerificationError(f"工单 {incident_id} 没有关联告警，无法确定要验证哪个服务")
    service = alerts[0].service

    total = max(1, attempts if attempts is not None else settings.verify_attempts)
    interval = interval_s if interval_s is not None else settings.verify_interval_s
    trace = trace_id or incident.trace_id

    report = VerificationReport(
        incident_id=str(incident.id), service=service, state=incident.state, healthy=False
    )

    all_healthy = True
    for index in range(1, total + 1):
        result = await tools.verify_health(service, checks or DEFAULT_CHECKS)
        healthy = bool(result.ok and result.data.get("healthy"))
        attempt = VerificationAttempt(
            attempt=index,
            healthy=healthy,
            latency_ms=result.latency_ms,
            detail={"error": result.error} if not result.ok else dict(result.data),
        )
        report.attempts.append(attempt)
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_VERIFY_RESULT,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(
                attempt=index,
                healthy=healthy,
                latency_ms=result.latency_ms,
                service=service,
                checks=checks or DEFAULT_CHECKS,
            ),
            reason=f"健康检查第 {index}/{total} 次：{'通过' if healthy else '不通过'}",
            trace_id=trace,
        )
        if not healthy:
            all_healthy = False
            break
        if index < total and interval > 0:
            await asyncio.sleep(interval)

    report.healthy = all_healthy
    if all_healthy:
        incident = await repo.transition(
            session,
            incident.id,
            "healthy",
            payload={"trace_id": trace, "attempts": len(report.attempts), "service": service},
        )
        resolved_at = datetime.now(UTC)
        incident.resolved_at = resolved_at
        incident.verification = {
            "healthy": True,
            "attempts": [a.as_dict() for a in report.attempts],
            "finished_at": resolved_at.isoformat(),
        }
        await session.flush()
        report.resolved_at = resolved_at.isoformat()
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_INCIDENT_RESOLVED,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(state="RESOLVED", attempts=len(report.attempts), service=service),
            reason=f"连续 {len(report.attempts)} 次健康检查通过，工单关闭",
            trace_id=trace,
        )
        log.info("incident_resolved", incident_id=str(incident.id), attempts=len(report.attempts))
    else:
        reason = f"连续健康检查未通过（第 {len(report.attempts)} 次不健康，服务 {service}）"
        incident = await repo.transition(
            session,
            incident.id,
            "not_healthy",
            payload={"trace_id": trace, "attempts": len(report.attempts), "reason": reason},
        )
        incident.escalated_reason = reason
        incident.verification = {
            "healthy": False,
            "attempts": [a.as_dict() for a in report.attempts],
            "finished_at": datetime.now(UTC).isoformat(),
        }
        await session.flush()
        report.escalated_reason = reason
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_INCIDENT_ESCALATED,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(state="ESCALATED", attempts=len(report.attempts), reason=reason),
            reason=reason,
            trace_id=trace,
        )
        sent = await notify.send(
            "verify_failed",
            "验证未通过，需要人工介入",
            {"incident_id": str(incident.id), "service": service, "reason": reason, "trace_id": trace},
        )
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_NOTIFY_SENT,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(sent=sent.sent, channel=sent.channel),
            reason=f"验证失败通知（{sent.channel}）",
            trace_id=trace,
        )
        log.warning("incident_escalated", incident_id=str(incident.id), reason=reason)

    report.state = incident.state
    return report
