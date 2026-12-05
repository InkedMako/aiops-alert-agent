"""手工执行一个方案（P2 演示/联调用）。

用法：
  # 低风险方案：不需要令牌
  .venv\\Scripts\\python.exe scripts\\execute_plan.py --plan-id <uuid>

  # 中高风险方案：先审批拿令牌，再执行
  .venv\\Scripts\\python.exe scripts\\execute_plan.py --plan-id <uuid> --token <token> --attempt 1

  # 看方案状态
  .venv\\Scripts\\python.exe scripts\\execute_plan.py --plan-id <uuid> --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid

from sqlalchemy import select

from app.db import session_scope
from app.models import Diagnosis, Execution, Incident, Plan
from app.services import executor


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan-id", required=True)
    parser.add_argument("--token", default=None)
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    plan_id = uuid.UUID(args.plan_id)

    if args.dry_run:
        async with session_scope() as session:
            plan = await session.get(Plan, plan_id)
            if plan is None:
                print("方案不存在")
                return 2
            diagnosis = await session.get(Diagnosis, plan.diagnosis_id)
            incident = await session.get(Incident, diagnosis.incident_id) if diagnosis else None
            rows = (
                (await session.execute(select(Execution).where(Execution.plan_id == plan_id))).scalars().all()
            )
            print(
                json.dumps(
                    {
                        "plan_id": str(plan.id),
                        "risk_level": plan.risk_level,
                        "plan_status": plan.status,
                        "incident_state": incident.state if incident else None,
                        "required_approvals": plan.required_approvals,
                        "actions": plan.actions,
                        "executions": [
                            {
                                "action_index": r.action_index,
                                "status": r.status,
                                "key": r.idempotency_key[:12],
                            }
                            for r in rows
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return 0

    try:
        async with session_scope() as session:
            report = await executor.execute_plan(session, plan_id, token=args.token, attempt_no=args.attempt)
    except executor.ExecutionError as exc:
        print(f"[FAIL] {exc}")
        return 1

    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    return 0 if not report.failed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
