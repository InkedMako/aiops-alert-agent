"""回滚链路演示：构造一个"可逆动作 + 必失败动作"的方案，走真实审批/执行 HTTP 接口。

**说明**：方案动作是脚本构造的（不经过模型），目的是验证执行器的回滚链路本身；
模型生成的方案里是否有可逆动作，取决于诊断结果。

用法（先起服务，并用 MOCK_FAIL_ACTIONS 指定要失败的步骤）：
  # 回滚成功路径：clear_disk 失败，scale_out 被回滚
  $env:MOCK_FAIL_ACTIONS='clear_disk'
  .venv\\Scripts\\python.exe scripts\\demo_rollback.py --tag ok

  # 回滚失败路径：clear_disk 和 rollback:scale_in 都失败 → ESCALATED
  $env:MOCK_FAIL_ACTIONS='clear_disk,rollback:scale_in'
  .venv\\Scripts\\python.exe scripts\\demo_rollback.py --tag fail
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime

import httpx

from app.db import session_scope
from app.models import Incident
from app.services import repository as repo

BASE = "http://127.0.0.1:8090"
ACTIONS = [
    {"tool": "scale_out", "target": "api-{tag}", "params": {"replicas": 4}, "risk": "medium"},
    {"tool": "clear_disk", "target": "db-{tag}", "params": {}, "risk": "medium"},
]


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", required=True, help="唯一后缀，避免幂等键冲突")
    parser.add_argument("--service", default="order-api")
    args = parser.parse_args()

    tag = args.tag
    actions = [{**a, "target": a["target"].format(tag=tag)} if "target" in a else a for a in ACTIONS]

    async with session_scope() as session:
        incident = await repo.create_incident(
            session,
            title=f"demo-rollback-{tag}: 构造方案（验证回滚链路）",
            severity="critical",
            dedup_key=f"demo-rollback-{tag}-{uuid.uuid4().hex[:6]}",
        )
        for event in ("alert_received", "dedup_done"):
            await repo.transition(session, incident.id, event)
        diagnosis = await repo.save_diagnosis(
            session,
            incident_id=incident.id,
            root_cause="演示：容量不足 + 磁盘告警（脚本构造，非模型输出）",
            confidence=0.9,
            evidence=[],
            model="script",
            prompt_tokens=0,
            completion_tokens=0,
            latency_ms=0,
        )
        await repo.transition(session, incident.id, "diagnosis_ok")
        plan = await repo.save_plan(session, diagnosis_id=diagnosis.id, actions=actions, risk_level="medium")
        await repo.transition(session, incident.id, "risk_medium_or_high")
        incident_id, plan_id = incident.id, plan.id

    async with httpx.AsyncClient(base_url=BASE, timeout=30.0) as client:
        approved = await client.post(
            f"/approvals/{plan_id}/approve",
            headers={"X-Actor": "alice"},
            json={"comment": "回滚链路演示"},
        )
        approved.raise_for_status()
        token = approved.json().get("token")
        executed = await client.post(f"/plans/{plan_id}/execute", json={"token": token})
        executed.raise_for_status()
        report = executed.json()

    async with session_scope() as session:
        final = await session.get(Incident, incident_id)
        state = final.state

    print(
        json.dumps(
            {
                "incident_id": str(incident_id),
                "plan_id": str(plan_id),
                "state": state,
                "executed": report["executed"],
                "failed": report["failed"],
                "rolled_back": report["rolled_back"],
                "unrecoverable": report["unrecoverable"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"started_at={datetime.now(UTC).isoformat()}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
