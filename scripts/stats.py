"""运维指标：执行失败率、回滚成功率、审批时长、验证通过率、状态停留 P50/P95。

用法：
  .venv\\Scripts\\python.exe scripts\\stats.py
  .venv\\Scripts\\python.exe scripts\\stats.py --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.db import session_scope
from app.services import stats


def _fmt(value: float | None, unit: str = "") -> str:
    return "-" if value is None else f"{value}{unit}"


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    async with session_scope() as session:
        data = await stats.summary(session)

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    executions = data["executions"]
    rollback = data["rollback"]
    approval = data["approval"]
    verification = data["verification"]

    print("== 执行 ==")
    print(f"  总数={executions['total']}  失败率={_fmt(executions['failure_rate'])}")
    print(f"  分状态={executions['by_status']}")
    print("== 回滚 ==")
    print(
        f"  尝试={rollback['attempted']}  成功={rollback['succeeded']}  失败={rollback['failed']}  "
        f"不可回滚={rollback['unrecoverable']}  成功率={_fmt(rollback['success_rate'])}"
    )
    print("== 审批 ==")
    print(f"  决定={approval['decisions']}")
    latency = approval["latency"]
    print(
        f"  等待时长: 样本={latency['samples']} avg={_fmt(latency['avg_s'], 's')} "
        f"p50={_fmt(latency['p50_s'], 's')} p95={_fmt(latency['p95_s'], 's')}"
    )
    print("== 验证 ==")
    print(
        f"  已验证工单={verification['verified_incidents']}  通过={verification['healthy']}  "
        f"不通过={verification['unhealthy']}  通过率={_fmt(verification['pass_rate'])}"
    )
    print("== 状态停留（离开该状态时）==")
    for row in data["state_dwell"]:
        print(
            f"  {row['state']:<20} samples={row['samples']:<5} "
            f"avg={_fmt(row['avg_s'], 's')} p50={_fmt(row['p50_s'], 's')} p95={_fmt(row['p95_s'], 's')}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
