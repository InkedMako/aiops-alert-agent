"""真实链路最小验证：一条告警进来自动走到"诊断 + 方案"。

链路：告警 → 落库 → 指纹去重聚工单 → 取证（ev-*）→ 模型诊断 → 存诊断/方案 → 状态推进。

用法：
    python -m scripts.demo_chain              # 进程内直连（默认，不需要起 uvicorn）
    python -m scripts.demo_chain --via-http    # 走真实 HTTP 入口（需先起服务）
    python -m scripts.demo_chain --service order-api --alertname DiskUsageHigh

注意：默认要求 ``llm_provider != mock`` 且 key 存在，否则直接失败——这是防止"拿桩数据
当结论"的硬闸门。真要离线调试再显式加 ``--allow-mock``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from typing import Any

import httpx
from sqlalchemy import select

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db import session_scope
from app.models import Diagnosis, Incident, IncidentEvent, Plan
from app.services import repository as repo
from app.services.diagnosis import SYSTEM_PROMPT, build_user_prompt
from app.services.pipeline import ingest_alerts, run_incident
from app.services.telemetry import collect_evidence

DEFAULT_SERVICE = "order-api"
DEFAULT_ALERTS = [
    {"alertname": "DiskUsageHigh", "severity": "critical", "status": "firing"},
    {"alertname": "UpstreamTimeout", "severity": "warning", "status": "firing"},
]
BASE_URL = "http://127.0.0.1:8090"


def _payload(service: str, alerts: list[dict]) -> dict[str, Any]:
    return {
        "version": "4",
        "status": "firing",
        "receiver": "aiops",
        "groupKey": f"demo:{service}",
        "alerts": [
            {
                "status": a.get("status", "firing"),
                "labels": {
                    "alertname": a.get("alertname", "UnknownAlert"),
                    "service": service,
                    "severity": a.get("severity", "warning"),
                    "cluster": "demo-1",
                    "instance": f"{service}-0",
                },
                "annotations": {"summary": a.get("alertname", "")},
            }
            for a in alerts
        ],
    }


def _check_provider(allow_mock: bool) -> str:
    cfg = get_settings()
    if cfg.llm_provider == "mock" and not allow_mock:
        print("[FATAL] llm_provider=mock：这不是真实链路。设 LLM_PROVIDER=deepseek 或加 --allow-mock。")
        raise SystemExit(3)
    if cfg.llm_provider == "deepseek":
        key = (cfg.deepseek_api_key or cfg.llm_api_key or os.environ.get("DEEPSEEK_API_KEY", "")).strip()
        if not key:
            print("[FATAL] 缺少 DEEPSEEK_API_KEY：先设环境变量再跑（key 只在进程里，不落盘）。")
            raise SystemExit(4)
        print(f"provider=deepseek  model={cfg.llm_model}  base_url={cfg.llm_base_url}")
    else:
        print(f"provider={cfg.llm_provider}  model={cfg.llm_model}  base_url={cfg.llm_base_url}")
    return cfg.llm_provider


async def _run_offline(
    service: str, alerts: list[dict], *, print_prompt: bool = False, fresh: bool = False
) -> dict[str, Any]:
    trace_id = uuid.uuid4().hex
    payload = _payload(service, alerts)
    async with session_scope() as session:
        decisions = await ingest_alerts(session, payload["alerts"], trace_id, fresh=fresh)
        created = [d for d in decisions if d["action"] == "create"]
        if not created:
            merged = decisions[0]
            print(f"[i] 命中已有工单 {merged['incident_id']}（{merged['reason']}），直接续跑诊断")
            incident_id = merged["incident_id"]
        else:
            incident_id = created[0]["incident_id"]
            print(f"[1] 告警落库: {len(decisions)} 条 → 工单 {incident_id}（create）")

    if print_prompt:
        # 只取证、不调模型：用来核对"模型到底看到了什么"
        alertnames = list(dict.fromkeys(a["labels"]["alertname"] for a in payload["alerts"]))
        evidence, scenario_id = await collect_evidence(service, alertnames)
        prompt = build_user_prompt(
            title=f"{service}: {alertnames[0]}",
            service=service,
            severity=payload["alerts"][0]["labels"]["severity"],
            alertnames=alertnames,
            evidence=evidence,
        )
        print(f"[2] 取证: {len(evidence)} 条（场景 {scenario_id}）")
        for item in evidence:
            print(f"    {item.as_prompt_line()}")
        print("\n--- SYSTEM ---\n" + SYSTEM_PROMPT)
        print("\n--- USER ---\n" + prompt)
        return {"incident_id": incident_id, "state": "no-llm-call", "trace_id": trace_id, "dry_run": True}

    async with session_scope() as session:
        result = await run_incident(session, uuid.UUID(incident_id), trace_id)
    result["trace_id"] = trace_id
    return result


async def _run_http(service: str, alerts: list[dict]) -> dict[str, Any]:
    cfg = get_settings()
    trace_id = uuid.uuid4().hex
    payload = _payload(service, alerts)
    headers = {"Authorization": f"Bearer {cfg.webhook_token}", "x-trace-id": trace_id}
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0) as client:
        resp = await client.post("/webhook/alertmanager", json=payload, headers=headers)
    resp.raise_for_status()
    body = resp.json()
    print(f"[1] POST /webhook/alertmanager → {resp.status_code}: {json.dumps(body, ensure_ascii=False)}")
    incident_ids = body.get("diagnose_queued") or [
        d["incident_id"] for d in body.get("decisions", []) if d.get("action") == "create"
    ]
    if not incident_ids and body.get("decisions"):
        incident_ids = [body["decisions"][0]["incident_id"]]
    if not incident_ids:
        raise SystemExit("[FATAL] 服务端没有返回工单 id")

    incident_id = incident_ids[0]
    deadline = time.time() + 180
    state = ""
    while time.time() < deadline:
        async with session_scope() as session:
            incident = await session.get(Incident, uuid.UUID(incident_id))
            state = incident.state if incident else ""
        if state in {"PROPOSED", "AWAITING_APPROVAL", "DEGRADED", "ESCALATED"}:
            break
        await asyncio.sleep(1.0)
    print(f"[2] 后台诊断完成，工单 {incident_id} 状态 {state}")
    return {"incident_id": incident_id, "state": state, "trace_id": trace_id}


async def _report(incident_id: str) -> None:
    async with session_scope() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        events = list(
            (
                await session.execute(
                    select(IncidentEvent)
                    .where(IncidentEvent.incident_id == uuid.UUID(incident_id))
                    .order_by(IncidentEvent.seq)
                )
            ).scalars()
        )
        diagnosis = (
            (
                await session.execute(
                    select(Diagnosis)
                    .where(Diagnosis.incident_id == uuid.UUID(incident_id))
                    .order_by(Diagnosis.created_at.desc())
                )
            )
            .scalars()
            .first()
        )
        plan = None
        if diagnosis is not None:
            plan = (
                (await session.execute(select(Plan).where(Plan.diagnosis_id == diagnosis.id)))
                .scalars()
                .first()
            )

        if incident is None:
            print("[FATAL] 工单不存在")
            raise SystemExit(5)

        print()
        print(f"=== 工单 {incident.id} ===")
        print(f"title     : {incident.title}")
        print(f"state     : {incident.state}  (version={incident.version})")
        alerts = await repo.incident_alerts(session, incident.id)
        for alert in alerts:
            print(f"alert     : [{alert.severity}] {alert.alertname} @ {alert.service} ({alert.status})")

        if diagnosis is None:
            print("[!] 没有诊断记录")
            return

        print()
        print("--- 诊断 ---")
        print(f"root_cause: {diagnosis.root_cause}")
        print(f"confidence: {diagnosis.confidence}")
        print(f"model     : {diagnosis.model}")
        print(f"tokens    : prompt={diagnosis.prompt_tokens} completion={diagnosis.completion_tokens}")
        print(f"latency   : {diagnosis.latency_ms} ms")
        print("evidence  :")
        known = (
            {e.id for e in (await collect_evidence(alerts[0].service, [a.alertname for a in alerts]))[0]}
            if alerts
            else set()
        )
        for item in diagnosis.evidence:
            eid = item.get("id")
            traceable = "可回查" if eid in known else "??"
            print(
                f"  - {eid} [{item.get('source')}/{item.get('service')}] {item.get('summary')}  → {traceable}"
            )
            if eid in known:
                print(f"      detail: {json.dumps(item.get('detail'), ensure_ascii=False)}")

        if plan is not None:
            print()
            print("--- 方案 ---")
            print(f"risk_level: {plan.risk_level}   status: {plan.status}")
            print(json.dumps(plan.actions, ensure_ascii=False, indent=2))

        print()
        print("--- 事件时间线 ---")
        for event in events:
            seq = f"#{event.seq}"
            if event.from_state is None:
                print(f"  {seq} [建档] 初始状态 {event.to_state}  event={event.event}")
            elif event.from_state == event.to_state:
                # 合并这类事件不改变状态，硬画成 "X → X" 会误导
                print(f"  {seq} [{event.to_state}] 状态未变  event={event.event}")
            else:
                print(f"  {seq} {event.from_state} → {event.to_state}  event={event.event}")


async def main() -> int:
    parser = argparse.ArgumentParser(description="真实链路最小验证：告警 → 诊断 → 方案")
    parser.add_argument("--service", default=DEFAULT_SERVICE)
    parser.add_argument("--alertname", action="append", help="可重复；默认 DiskUsageHigh + UpstreamTimeout")
    parser.add_argument("--severity", default="critical", help="所有告警的 severity（演示用）")
    parser.add_argument("--via-http", action="store_true", help="走真实 HTTP 入口（需先起服务）")
    parser.add_argument("--allow-mock", action="store_true", help="允许 mock 模型（仅离线调试）")
    parser.add_argument("--print-prompt", action="store_true", help="只取证并打印 prompt，不调模型")
    parser.add_argument("--fresh", action="store_true", help="忽略去重窗口，强制新建工单（演示/复测）")
    parser.add_argument("--json", action="store_true", help="额外打印完整 JSON 结果")
    args = parser.parse_args()

    configure_logging("INFO")
    if not args.print_prompt:
        _check_provider(args.allow_mock)
    else:
        print("[dry-run] 只取证、打印 prompt，不调用模型")

    alerts = [{"alertname": name, "severity": args.severity} for name in (args.alertname or [])]
    if not alerts:
        alerts = DEFAULT_ALERTS

    started = time.perf_counter()
    result = (
        await _run_http(args.service, alerts)
        if args.via_http
        else await _run_offline(args.service, alerts, print_prompt=args.print_prompt, fresh=args.fresh)
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if not args.print_prompt:
        await _report(result["incident_id"])
    print()
    print(f"total wall time: {round((time.perf_counter() - started) * 1000, 1)} ms")

    state = result.get("state")
    if state in {"DEGRADED", "ESCALATED"}:
        print(f"[FAIL] 工单停在 {state}：{result.get('degraded') or result.get('skipped')}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
