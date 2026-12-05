"""把一个工单（或一条 trace）在库里留下的所有记录，按表打印出来。

用途：回答"这条告警每一步到底在库里留了什么"，也用来给评测做人工核对。

用法：
  .venv\\Scripts\\python.exe scripts\\trace_show.py --incident <incident_id>
  .venv\\Scripts\\python.exe scripts\\trace_show.py --trace <trace_id>
  .venv\\Scripts\\python.exe scripts\\trace_show.py --latest      # 最近一张工单
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from typing import Any

from sqlalchemy import select

from app.db import session_scope
from app.models import (
    Alert,
    Approval,
    AuditLog,
    Diagnosis,
    Execution,
    Incident,
    IncidentAlert,
    IncidentEvent,
    Plan,
)


def _short(value: Any, limit: int = 120) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _row(fields: list[tuple[str, Any]]) -> str:
    return "  " + "  ".join(f"{k}={v}" for k, v in fields if v not in (None, "", []))


async def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--incident", help="工单 id")
    group.add_argument("--trace", help="trace_id")
    group.add_argument("--latest", action="store_true", help="最近创建的一张工单")
    parser.add_argument("--json", action="store_true", help="额外输出机器可读 JSON")
    args = parser.parse_args()

    async with session_scope() as session:
        if args.incident:
            incident = await session.get(Incident, uuid.UUID(args.incident))
        elif args.trace:
            incident = (
                await session.execute(select(Incident).where(Incident.trace_id == args.trace).limit(1))
            ).scalar_one_or_none()
        else:
            incident = (
                await session.execute(select(Incident).order_by(Incident.created_at.desc()).limit(1))
            ).scalar_one_or_none()

        if incident is None:
            print("没有找到工单")
            return 2

        alerts = list(
            (
                await session.execute(
                    select(Alert)
                    .join(IncidentAlert, IncidentAlert.alert_id == Alert.id)
                    .where(IncidentAlert.incident_id == incident.id)
                    .order_by(Alert.created_at)
                )
            ).scalars()
        )
        relations = {
            row.alert_id: row.relation
            for row in (
                await session.execute(select(IncidentAlert).where(IncidentAlert.incident_id == incident.id))
            ).scalars()
        }
        events = list(
            (
                await session.execute(
                    select(IncidentEvent)
                    .where(IncidentEvent.incident_id == incident.id)
                    .order_by(IncidentEvent.seq)
                )
            ).scalars()
        )
        diagnoses = list(
            (
                await session.execute(
                    select(Diagnosis)
                    .where(Diagnosis.incident_id == incident.id)
                    .order_by(Diagnosis.created_at)
                )
            ).scalars()
        )
        plans = []
        for diagnosis in diagnoses:
            plans.extend(
                (await session.execute(select(Plan).where(Plan.diagnosis_id == diagnosis.id))).scalars()
            )
        executions: list[Execution] = []
        approvals: list[Approval] = []
        for plan in plans:
            executions.extend(
                (await session.execute(select(Execution).where(Execution.plan_id == plan.id))).scalars()
            )
            approvals.extend(
                (await session.execute(select(Approval).where(Approval.plan_id == plan.id))).scalars()
            )
        executions.sort(key=lambda r: (str(r.plan_id), r.action_index))

        audits = list(
            (
                await session.execute(
                    select(AuditLog)
                    .where(
                        (AuditLog.trace_id == incident.trace_id)
                        if incident.trace_id
                        else (AuditLog.object_id == str(incident.id))
                    )
                    .order_by(AuditLog.created_at)
                )
            ).scalars()
        )

        print(f"=== 工单 {incident.id} ===")
        print(
            _row(
                [
                    ("title", incident.title),
                    ("state", incident.state),
                    ("severity", incident.severity),
                    ("version", incident.version),
                    ("trace_id", incident.trace_id),
                ]
            )
        )
        print(
            _row(
                [
                    ("created_at", incident.created_at.isoformat()),
                    ("updated_at", incident.updated_at.isoformat() if incident.updated_at else None),
                    ("resolved_at", incident.resolved_at.isoformat() if incident.resolved_at else None),
                    ("escalated_reason", incident.escalated_reason),
                ]
            )
        )
        if incident.verification:
            v = incident.verification
            print(
                f"  verification: healthy={v.get('healthy')} attempts={len(v.get('attempts') or [])} "
                f"finished_at={v.get('finished_at')}"
            )

        print(f"\n--- alerts（{len(alerts)} 条） ---")
        for alert in alerts:
            print(
                _row(
                    [
                        ("service", alert.service),
                        ("alertname", alert.alertname),
                        ("severity", alert.severity),
                        ("status", alert.status),
                        ("relation", relations.get(alert.id)),
                        ("fingerprint", (alert.fingerprint or "")[:12]),
                        ("trace_id", (alert.trace_id or "")[:12]),
                    ]
                )
            )

        print(f"\n--- incident_events（{len(events)} 条，状态机事实来源） ---")
        for event in events:
            arrow = f"{event.from_state or '∅'}→{event.to_state}"
            print(f"  #{event.seq} {arrow:<22} event={event.event:<32} payload_keys={sorted(event.payload)}")

        print(f"\n--- diagnoses（{len(diagnoses)} 条） ---")
        for diagnosis in diagnoses:
            print(
                _row(
                    [
                        ("root_cause", _short(diagnosis.root_cause, 100)),
                        ("confidence", diagnosis.confidence),
                        ("model", diagnosis.model),
                        ("tokens", f"{diagnosis.prompt_tokens}+{diagnosis.completion_tokens}"),
                        ("latency_ms", diagnosis.latency_ms),
                        ("trace_id", (diagnosis.trace_id or "")[:12]),
                    ]
                )
            )
            for item in diagnosis.evidence:
                print(
                    f"    evidence {item.get('id')} [{item.get('source')}/{item.get('service')}] {_short(item.get('summary'), 80)}"
                )

        print(f"\n--- plans（{len(plans)} 条） ---")
        for plan in plans:
            print(
                _row(
                    [
                        ("risk_level", plan.risk_level),
                        ("status", plan.status),
                        ("trace_id", (plan.trace_id or "")[:12]),
                    ]
                )
            )
            for idx, action in enumerate(plan.actions):
                print(f"    [{idx}] {json.dumps(action, ensure_ascii=False)}")

        print(f"\n--- executions（{len(executions)} 条，执行记录） ---")
        for row in executions:
            print(
                _row(
                    [
                        ("action_index", row.action_index),
                        ("tool", (row.result or {}).get("action")),
                        ("target", row.target),
                        ("status", row.status),
                        ("key", row.idempotency_key[:12]),
                        ("trace_id", (row.trace_id or "")[:12]),
                    ]
                )
            )

        print(f"\n--- approvals（{len(approvals)} 条，审批票） ---")
        for row in approvals:
            print(
                _row(
                    [
                        ("approver", row.approver_id),
                        ("decision", row.decision),
                        ("comment", _short(row.comment, 40) if row.comment else None),
                        ("token_hash", (row.token_hash or "")[:12]),
                        ("expires_at", row.expires_at.isoformat() if row.expires_at else None),
                    ]
                )
            )

        print(f"\n--- audit_log（{len(audits)} 条，按 trace/对象匹配） ---")
        for audit in audits:
            print(
                _row(
                    [
                        ("actor", audit.actor),
                        ("action", audit.action),
                        ("object", f"{audit.object_type}:{str(audit.object_id)[:8]}"),
                        ("before", _short(audit.before, 60) if audit.before else None),
                        ("after", _short(audit.after, 90) if audit.after else None),
                    ]
                )
            )
            if audit.reason:
                print(f"    reason: {audit.reason}")

        if args.json:
            print("\n--- JSON ---")
            print(
                json.dumps(
                    {
                        "incident": str(incident.id),
                        "state": incident.state,
                        "trace_id": incident.trace_id,
                        "alerts": [a.alertname for a in alerts],
                        "events": [e.event for e in events],
                        "diagnosis": [
                            {
                                "root_cause": d.root_cause,
                                "confidence": d.confidence,
                                "model": d.model,
                                "tokens": d.prompt_tokens + d.completion_tokens,
                                "latency_ms": d.latency_ms,
                            }
                            for d in diagnoses
                        ],
                        "plans": [{"risk_level": p.risk_level, "actions": p.actions} for p in plans],
                        "audit": [{"actor": a.actor, "action": a.action} for a in audits],
                    },
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
