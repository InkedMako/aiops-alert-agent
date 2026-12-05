"""处置流水线：把一次告警落成工单，再走到"诊断 + 方案"。

最小可验证的真实链路（D3/D4）：
    告警 → 落库 → 指纹去重聚工单 → 取证（ev-*）→ 模型诊断 → 存诊断与方案 → 状态推进

当前止步于 ``PROPOSED`` / ``AWAITING_APPROVAL``：执行器、审批令牌、验证与回滚属于 D5+，
不在这里假装做完。重复调用是幂等的——已经在更后阶段的工单不会被重新诊断。
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models import Incident
from app.services import audit
from app.services import repository as repo
from app.services.clustering import metric_family, suppressed_by, upstream_of
from app.services.dedup import alert_fingerprint
from app.services.diagnosis import DiagnosisError, diagnose
from app.services.states import TERMINAL_STATES
from app.services.telemetry import collect_evidence

log = get_logger("app.services.pipeline")

#: 已经在这些状态及其后继时，不需要重新诊断
_ALREADY_DIAGNOSED = frozenset({"PROPOSED", "AWAITING_APPROVAL", "EXECUTING", "VERIFYING"})


def _parse_starts_at(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            # Python 3.11 的 fromisoformat 已支持结尾的 "Z"
            parsed = datetime.fromisoformat(value)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


async def ingest_alerts(
    session: AsyncSession, alerts: list[dict], trace_id: str, *, fresh: bool = False
) -> list[dict[str, Any]]:
    """把一批告警落库并聚合到工单，返回每条的处置决定。

    实现设计文档 6.1 的三层去重 + 抑制：
    1. **指纹级**：同指纹在窗口内重复到达 → 并入（且重复告警不再重复落行）；
    2. **时间窗级**：同服务 + **同指标族** 在窗口内 → 并入；
    3. **拓扑级**：当前服务的上游已有工单 → 并入上游工单（`config/topology.yaml`）；
    4. **抑制**：A 是 B 的已知症状且 B 同批出现 → A 不再独立建单，挂到 B 的工单下
       （`config/symptom_of.yaml`）。

    ``fresh`` 只给脚本/测试用：忽略本批之前的历史工单（本批内部照常聚合）。
    """
    cfg = get_settings()
    window = cfg.dedup_window_s
    cutoff = datetime.now(UTC) if fresh else None

    normalized: list[dict[str, Any]] = []
    for item in alerts:
        labels = dict(item.get("labels") or {})
        service = str(item.get("service") or labels.get("service") or "unknown")
        alertname = str(item.get("alertname") or labels.get("alertname") or "UnknownAlert")
        severity = str(item.get("severity") or labels.get("severity") or "warning")
        labels.setdefault("service", service)
        labels.setdefault("alertname", alertname)
        normalized.append(
            {
                "labels": labels,
                "service": service,
                "alertname": alertname,
                "severity": severity,
                "starts_at": _parse_starts_at(item.get("startsAt") or item.get("starts_at")),
                "raw": item,
                "fingerprint": alert_fingerprint(labels, alertname),
                "family": metric_family(alertname),
            }
        )

    present = {(a["service"], a["alertname"]) for a in normalized}
    present_services = {a["service"] for a in normalized}
    incident_by_key: dict[tuple[str, str], uuid.UUID] = {}
    results: list[dict[str, Any]] = []

    async def materialize(alert_ctx: dict[str, Any]) -> tuple[Any, bool]:
        """幂等落库：同指纹 + firing 的告警不重复插行。"""
        active = await repo.find_active_alert(session, alert_ctx["fingerprint"], alert_ctx["service"])
        if active is not None:
            return active, True
        alert = await repo.add_alert(
            session,
            fingerprint=alert_ctx["fingerprint"],
            service=alert_ctx["service"],
            alertname=alert_ctx["alertname"],
            severity=alert_ctx["severity"],
            labels=alert_ctx["labels"],
            starts_at=alert_ctx["starts_at"],
            raw=alert_ctx["raw"],
            trace_id=trace_id,
            family=alert_ctx["family"],
        )
        return alert, False

    async def merge_into(
        incident,
        alert,
        alert_ctx: dict[str, Any],
        reason: str,
        *,
        duplicate: bool,
        suppressed: bool,
    ) -> None:
        await repo.link_alert(session, incident.id, alert.id, "symptom")
        await repo.append_event(
            session,
            incident_id=incident.id,
            from_state=incident.state,
            to_state=incident.state,
            event="alert_merged",
            payload={
                "alertname": alert_ctx["alertname"],
                "fingerprint": alert_ctx["fingerprint"],
                "family": alert_ctx["family"],
                "trace_id": trace_id,
                "reason": reason,
                "duplicate_alert": duplicate,
                "suppressed": suppressed,
            },
        )
        results.append(
            {
                "alert_id": str(alert.id),
                "incident_id": str(incident.id),
                "action": "merge",
                "reason": f"{reason}（{incident.state}）",
                "suppressed": suppressed,
                "duplicate_alert": duplicate,
            }
        )

    # ---- 第一遍：处理不是症状的告警（建单 / 并入）----
    for ctx in normalized:
        if suppressed_by(ctx["alertname"], ctx["service"], present) is not None:
            continue

        alert, duplicate = await materialize(ctx)
        existing = await repo.find_open_incident(session, ctx["fingerprint"], window, cutoff=cutoff)
        reason = "同指纹告警在窗口内重复到达"
        suppressed = False
        if existing is None:
            by_family = await repo.find_open_incident_by_service(
                session, ctx["service"], window, cutoff=cutoff, family=ctx["family"]
            )
            if by_family is not None:
                existing = by_family
                reason = f"同服务 {ctx['service']} 同指标族 {ctx['family']} 在 {window}s 内已聚合"
        if existing is None:
            upstream = upstream_of(ctx["service"], present_services)
            if upstream is not None:
                upstream_incident = incident_by_key.get(
                    (upstream, "")
                ) or await repo.find_open_incident_by_service(session, upstream, window, cutoff=cutoff)
                if upstream_incident is not None:
                    existing = upstream_incident
                    reason = f"拓扑级：{ctx['service']} 的上游 {upstream} 已有工单"

        if existing is not None:
            await merge_into(existing, alert, ctx, reason, duplicate=duplicate, suppressed=suppressed)
            incident_by_key[(ctx["service"], ctx["alertname"])] = existing.id
            continue

        title = f"{ctx['service']}: {ctx['alertname']}" if ctx["service"] != "unknown" else ctx["alertname"]
        incident, created = await repo.create_incident_or_get(
            session,
            title=title,
            severity=ctx["severity"],
            dedup_key=ctx["fingerprint"],
            trace_id=trace_id,
        )
        incident_by_key[(ctx["service"], ctx["alertname"])] = incident.id
        if not created:
            # 并发写者抢先建了同一指纹的工单：当作并入处理
            await merge_into(
                incident,
                alert,
                ctx,
                "并发创建冲突：并入已存在工单",
                duplicate=duplicate,
                suppressed=False,
            )
            continue

        await repo.link_alert(session, incident.id, alert.id, "primary")
        await repo.append_event(
            session,
            incident_id=incident.id,
            from_state=None,
            to_state="RECEIVED",
            event="incident_created",
            payload={"trace_id": trace_id, "alertname": ctx["alertname"]},
        )
        await repo.transition(session, incident.id, "alert_received")
        await repo.transition(session, incident.id, "dedup_done")
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_INCIDENT_CREATED,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(
                title=title,
                severity=ctx["severity"],
                state="DIAGNOSING",
                dedup_key=ctx["fingerprint"],
                family=ctx["family"],
            ),
            reason="窗口内无同指纹/同族/拓扑上级工单，新建工单",
            trace_id=trace_id,
        )
        results.append(
            {
                "alert_id": str(alert.id),
                "incident_id": str(incident.id),
                "action": "create",
                "reason": "窗口内无同指纹/同族/拓扑上级工单",
                "suppressed": False,
                "duplicate_alert": duplicate,
            }
        )

    # ---- 第二遍：处理被抑制的症状（挂到根因告警的工单下）----
    for ctx in normalized:
        parent = suppressed_by(ctx["alertname"], ctx["service"], present)
        if parent is None:
            continue
        alert, duplicate = await materialize(ctx)
        parent_incident = incident_by_key.get((ctx["service"], parent))
        if parent_incident is not None:
            parent_incident = await session.get(Incident, parent_incident)
        if parent_incident is None:
            parent_fp = next(
                (
                    a["fingerprint"]
                    for a in normalized
                    if a["service"] == ctx["service"] and a["alertname"] == parent
                ),
                None,
            )
            if parent_fp:
                parent_incident = await repo.find_open_incident(session, parent_fp, window, cutoff=cutoff)
        if parent_incident is None:
            # 父告警不在本批（只在配置里）：退化成独立建单，不能丢告警
            title = (
                f"{ctx['service']}: {ctx['alertname']}" if ctx["service"] != "unknown" else ctx["alertname"]
            )
            incident, created = await repo.create_incident_or_get(
                session,
                title=title,
                severity=ctx["severity"],
                dedup_key=ctx["fingerprint"],
                trace_id=trace_id,
            )
            incident_by_key[(ctx["service"], ctx["alertname"])] = incident.id
            if created:
                await repo.link_alert(session, incident.id, alert.id, "primary")
                await repo.append_event(
                    session,
                    incident_id=incident.id,
                    from_state=None,
                    to_state="RECEIVED",
                    event="incident_created",
                    payload={"trace_id": trace_id, "alertname": ctx["alertname"]},
                )
                await repo.transition(session, incident.id, "alert_received")
                await repo.transition(session, incident.id, "dedup_done")
                results.append(
                    {
                        "alert_id": str(alert.id),
                        "incident_id": str(incident.id),
                        "action": "create",
                        "reason": f"症状 {ctx['alertname']} 的根因 {parent} 不在本批，独立建单",
                        "suppressed": False,
                        "duplicate_alert": duplicate,
                    }
                )
            else:
                await merge_into(
                    incident,
                    alert,
                    ctx,
                    "并发创建冲突：并入已存在工单",
                    duplicate=duplicate,
                    suppressed=True,
                )
            continue

        await merge_into(
            parent_incident,
            alert,
            ctx,
            f"抑制：{ctx['alertname']} 是 {parent} 的已知症状",
            duplicate=duplicate,
            suppressed=True,
        )

    return results


async def run_incident(session: AsyncSession, incident_id, trace_id: str, *, llm=None) -> dict[str, Any]:
    """取证 + 模型诊断 + 落方案，并把工单推到 ``PROPOSED`` / ``AWAITING_APPROVAL``。"""
    started = time.perf_counter()
    incident = await session.get(Incident, incident_id)
    if incident is None:
        raise LookupError(f"incident {incident_id} not found")

    if incident.state in TERMINAL_STATES:
        return {"incident_id": str(incident_id), "skipped": f"终态 {incident.state}"}
    if incident.state in _ALREADY_DIAGNOSED:
        return {"incident_id": str(incident_id), "skipped": f"已完成诊断（{incident.state}）"}

    alerts = await repo.incident_alerts(session, incident_id)
    if not alerts:
        return {"incident_id": str(incident_id), "skipped": "工单没有关联告警"}

    primary = alerts[0]
    service = primary.service
    alertnames = list(dict.fromkeys(a.alertname for a in alerts))

    evidence, scenario_id = await collect_evidence(service, alertnames)
    if not evidence:
        await repo.transition(
            session,
            incident_id,
            "model_timeout/invalid_output",
            payload={"reason": f"服务 {service} 无可用取证数据", "trace_id": trace_id},
        )
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_INCIDENT_DEGRADED,
            object_type="incident",
            object_id=incident_id,
            after=audit.snapshot(state="DEGRADED", service=service),
            reason="取证为空：没有指标/日志/变更可引用，拒绝让模型无证据推断",
            trace_id=trace_id,
        )
        return {
            "incident_id": str(incident_id),
            "degraded": f"服务 {service} 没有取证数据，已转 DEGRADED",
            "state": "DEGRADED",
        }

    try:
        result = await diagnose(
            title=incident.title,
            service=service,
            severity=primary.severity,
            alertnames=alertnames,
            evidence=evidence,
            llm=llm,
        )
    except DiagnosisError as exc:
        await repo.transition(
            session,
            incident_id,
            "model_timeout/invalid_output",
            payload={"reason": str(exc), "trace_id": trace_id},
        )
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_INCIDENT_DEGRADED,
            object_type="incident",
            object_id=incident_id,
            after=audit.snapshot(state="DEGRADED", service=service),
            reason=f"诊断失败：{exc}",
            trace_id=trace_id,
        )
        return {
            "incident_id": str(incident_id),
            "degraded": str(exc),
            "state": "DEGRADED",
        }

    evidence_by_id = {e.id: e for e in evidence}
    diagnosis = await repo.save_diagnosis(
        session,
        incident_id=incident_id,
        root_cause=result.root_cause,
        confidence=result.confidence,
        evidence=[evidence_by_id[eid].as_dict() for eid in result.evidence_ids],
        model=result.model,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        latency_ms=result.latency_ms,
        trace_id=trace_id,
    )
    plan = await repo.save_plan(
        session,
        diagnosis_id=diagnosis.id,
        actions=result.actions,
        risk_level=result.risk_level,
        trace_id=trace_id,
    )

    await repo.transition(
        session,
        incident_id,
        "diagnosis_ok",
        payload={
            "trace_id": trace_id,
            "diagnosis_id": str(diagnosis.id),
            "risk_level": result.risk_level,
            "model": result.model,
            "attempts": result.attempts,
        },
    )

    next_step = "等待执行器（D5 未接入）"
    if result.risk_level in ("medium", "high"):
        await repo.transition(
            session,
            incident_id,
            "risk_medium_or_high",
            payload={"trace_id": trace_id, "plan_id": str(plan.id), "risk_level": result.risk_level},
        )
        next_step = "待人工审批（审批令牌 D6 未接入）"

    await audit.write(
        session,
        actor=audit.ACTOR_MODEL,
        action=audit.ACTION_PLAN_PROPOSED,
        object_type="plan",
        object_id=plan.id,
        before=audit.snapshot(status="draft"),
        after=audit.snapshot(
            status="draft",
            risk_level=result.risk_level,
            actions=len(result.actions),
            model=result.model,
            confidence=result.confidence,
        ),
        reason=f"模型诊断完成（attempts={result.attempts}，工具表重算风险 {result.risk_level}）",
        trace_id=trace_id,
    )

    log.info(
        "incident_diagnosed",
        incident_id=str(incident_id),
        risk=result.risk_level,
        confidence=result.confidence,
        tokens=result.prompt_tokens + result.completion_tokens,
        latency_ms=result.latency_ms,
        elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
    )

    return {
        "incident_id": str(incident_id),
        "trace_id": trace_id,
        "service": service,
        "scenario": scenario_id,
        "evidence": [e.as_dict() for e in evidence],
        "diagnosis": {
            "id": str(diagnosis.id),
            "root_cause": result.root_cause,
            "confidence": result.confidence,
            "evidence_ids": result.evidence_ids,
            "model": result.model,
            "provider": result.provider,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "latency_ms": result.latency_ms,
            "attempts": result.attempts,
            "notes": result.notes,
        },
        "plan": {
            "id": str(plan.id),
            "actions": result.actions,
            "risk_level": result.risk_level,
            "status": plan.status,
        },
        "state": (await session.get(Incident, incident_id)).state,
        "next_step": next_step,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
