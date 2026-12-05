"""清理"同一指纹多张活工单"的历史脏数据，然后才能建部分唯一索引。

背景：`uq_incidents_open_dedup` 要求同一 `dedup_key` 同时最多一张未终结工单。
早期版本没有这个约束，历史库里可能存在重复。这个脚本按"保留最早的一张，
其余走 manual_takeover 升级"的方式收敛，不删任何数据（全部留审计）。

用法：
  .venv\\Scripts\\python.exe scripts\\dedupe_open_incidents.py --dry-run
  .venv\\Scripts\\python.exe scripts\\dedupe_open_incidents.py --yes
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select

from app.db import session_scope
from app.models import Incident
from app.services import audit
from app.services import repository as repo
from app.services.states import TERMINAL_STATES


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true", help="确认执行")
    args = parser.parse_args()

    async with session_scope() as session:
        rows = list(
            (
                await session.execute(
                    select(Incident)
                    .where(Incident.state.not_in(list(TERMINAL_STATES)))
                    .order_by(Incident.dedup_key, Incident.created_at)
                )
            ).scalars()
        )

        seen: dict[str, Incident] = {}
        extras: list[Incident] = []
        for incident in rows:
            if incident.dedup_key not in seen:
                seen[incident.dedup_key] = incident
            else:
                extras.append(incident)

        print(f"未终结工单 {len(rows)} 张，其中同指纹重复 {len(extras)} 张")
        for incident in extras[:30]:
            print(f"  {incident.id} {incident.state} key={incident.dedup_key[:12]} {incident.title}")

        if not extras:
            return 0
        if args.dry_run or not args.yes:
            print("（dry-run / 未加 --yes，不改动）")
            return 0

        for incident in extras:
            await repo.transition(
                session,
                incident.id,
                "manual_takeover",
                payload={"reason": "duplicate_open_incident_cleanup"},
            )
            incident.escalated_reason = "同一指纹存在多张活工单，收敛时升级"
            await audit.write(
                session,
                actor=audit.ACTOR_SYSTEM,
                action=audit.ACTION_MANUAL_TAKEOVER,
                object_type="incident",
                object_id=incident.id,
                after=audit.snapshot(state="ESCALATED", reason="duplicate_open_incident_cleanup"),
                reason="历史脏数据收敛：同指纹重复活工单",
                trace_id=incident.trace_id,
            )
        await session.flush()
        print(f"已收敛 {len(extras)} 张重复工单（升级为 ESCALATED，未删除）")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
