"""seed 审批人（demo 用）。重复执行是幂等的。

用法：
  .venv\\Scripts\\python.exe scripts\\seed_users.py
  .venv\\Scripts\\python.exe scripts\\seed_users.py --deactivate alice
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select

from app.db import session_scope
from app.models import User

DEFAULT_USERS = [
    ("alice", "oncall"),  # 一线值班
    ("bob", "sre"),  # SRE，可批中风险
    ("carol", "manager"),  # 值班主管，可批高风险
    ("dave", "auditor"),  # 审计只读
]


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--deactivate", help="把某个用户标记为禁用")
    args = parser.parse_args()

    async with session_scope() as session:
        if args.deactivate:
            user = (
                await session.execute(select(User).where(User.name == args.deactivate))
            ).scalar_one_or_none()
            if user is None:
                print(f"用户 {args.deactivate} 不存在")
                return 2
            user.active = False
            print(f"已禁用 {args.deactivate}")
            return 0

        created = 0
        for name, role in DEFAULT_USERS:
            exists = (await session.execute(select(User).where(User.name == name))).scalar_one_or_none()
            if exists is not None:
                print(f"已存在 {name} ({exists.role}, active={exists.active})")
                continue
            session.add(User(name=name, role=role, active=True))
            created += 1
            print(f"新建 {name} ({role})")
        print(f"完成：新增 {created} 个用户")

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
