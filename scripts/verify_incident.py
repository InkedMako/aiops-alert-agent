"""手工跑一次验证（P3 演示/联调）。

用法：
  .venv\\Scripts\\python.exe scripts\\verify_incident.py --incident <uuid>
  .venv\\Scripts\\python.exe scripts\\verify_incident.py --incident <uuid> --attempts 2 --interval 1
  .venv\\Scripts\\python.exe scripts\\verify_incident.py --latest
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid

from sqlalchemy import select

from app.db import session_scope
from app.models import Incident
from app.services import verifier


async def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--incident", help="工单 id")
    group.add_argument("--latest", action="store_true", help="最近一张 VERIFYING 工单")
    parser.add_argument("--attempts", type=int, default=None)
    parser.add_argument("--interval", type=float, default=None)
    args = parser.parse_args()

    if args.latest:
        async with session_scope() as session:
            row = (
                (
                    await session.execute(
                        select(Incident)
                        .where(Incident.state == "VERIFYING")
                        .order_by(Incident.updated_at.desc())
                    )
                )
                .scalars()
                .first()
            )
        if row is None:
            print("没有处于 VERIFYING 的工单")
            return 2
        incident_id = row.id
    else:
        incident_id = uuid.UUID(args.incident)

    try:
        async with session_scope() as session:
            report = await verifier.verify_incident(
                session, incident_id, attempts=args.attempts, interval_s=args.interval
            )
    except verifier.VerificationError as exc:
        print(f"[FAIL] {exc}")
        return 1

    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    return 0 if report.healthy else 3


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
