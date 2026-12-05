"""把超时未处理的审批单升级人工（不自动放行）。

生产上由 cron / arq cron 每 5 分钟跑一次；这里给手工入口。

用法：
  .venv\\Scripts\\python.exe scripts\\expire_approvals.py
  .venv\\Scripts\\python.exe scripts\\expire_approvals.py --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import get_settings
from app.db import session_scope
from app.models import Incident


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--timeout-seconds", type=int, default=None)
    args = parser.parse_args()

    settings = get_settings()
    timeout = args.timeout_seconds or settings.approval_timeout_s
    cutoff = datetime.now(UTC) - timedelta(seconds=timeout)

    if args.dry_run:
        async with session_scope() as session:
            rows = list(
                (
                    await session.execute(
                        select(Incident).where(
                            Incident.state == "AWAITING_APPROVAL", Incident.updated_at < cutoff
                        )
                    )
                ).scalars()
            )
        print(f"超过 {timeout}s 未审批的工单：{len(rows)}")
        for inc in rows:
            print(f"  {inc.id} {inc.title} updated_at={inc.updated_at}")
        return 0

    from app.services.approvals import expire_overdue

    async with session_scope() as session:
        expired = await expire_overdue(session)
    print(f"已升级 {len(expired)} 张审批超时的工单")
    for item in expired:
        print(f"  {item['incident_id']} -> {item['state']}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
