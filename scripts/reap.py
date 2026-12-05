"""手工跑一次僵尸工单回收（生产上由 cron / arq cron 定时跑，这里给个可直接用的入口）。

用法：
  .venv\\Scripts\\python.exe scripts\\reap.py               # 默认阈值 900s，真改库
  .venv\\Scripts\\python.exe scripts\\reap.py --dry-run     # 只列，不改
  .venv\\Scripts\\python.exe scripts\\reap.py --stale-seconds 120
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.db import session_scope
from app.services.reaper import DEFAULT_STALE_AFTER_S, find_stale, reap_stale


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stale-seconds", type=int, default=DEFAULT_STALE_AFTER_S)
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.dry_run:
        async with session_scope() as session:
            stale = await find_stale(session, stale_after_s=args.stale_seconds, limit=args.limit)
            if not stale:
                print(f"没有停留超过 {args.stale_seconds}s 的进行中工单")
                return 0
            print(f"将回收 {len(stale)} 张工单：")
            for inc in stale:
                print(f"  {inc.id} {inc.state} updated_at={inc.updated_at}")
        return 0

    async with session_scope() as session:
        reaped = await reap_stale(session, stale_after_s=args.stale_seconds, limit=args.limit)
    if not reaped:
        print(f"没有停留超过 {args.stale_seconds}s 的进行中工单")
        return 0
    print(f"已回收 {len(reaped)} 张工单：")
    for item in reaped:
        print(f"  {item.incident_id} {item.from_state} -> {item.to_state} (停留 {item.age_s}s)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
