"""清理集成测试留下的工单（只删 ``dedup_key`` 以 ``it-`` 开头的测试数据）。

生产库里不该有这些；跑完测试后清一下，避免污染待审批列表。

用法：
  .venv\\Scripts\\python.exe scripts\\clean_test_data.py --dry-run
  .venv\\Scripts\\python.exe scripts\\clean_test_data.py --yes
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, select

from app.db import session_scope
from app.models import Alert, Diagnosis, Incident, IncidentAlert, IncidentEvent, Plan, User

BACKUP_DIR = Path(__file__).resolve().parents[1] / "_env-backup" / "testdata"


def _row(obj) -> dict:
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


async def _backup(session, ids: list) -> Path:
    """删除前把涉及的行导出成 JSON，留一条回退路。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUP_DIR / f"incidents-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.json"
    payload: dict[str, list[dict]] = {
        "incidents": [
            _row(i) for i in (await session.execute(select(Incident).where(Incident.id.in_(ids)))).scalars()
        ],
        "events": [
            _row(e)
            for e in (
                await session.execute(select(IncidentEvent).where(IncidentEvent.incident_id.in_(ids)))
            ).scalars()
        ],
        "links": [
            _row(x)
            for x in (
                await session.execute(select(IncidentAlert).where(IncidentAlert.incident_id.in_(ids)))
            ).scalars()
        ],
    }
    diagnosis_ids = [
        d.id
        for d in (await session.execute(select(Diagnosis).where(Diagnosis.incident_id.in_(ids)))).scalars()
    ]
    payload["diagnoses"] = [
        _row(d)
        for d in (await session.execute(select(Diagnosis).where(Diagnosis.id.in_(diagnosis_ids)))).scalars()
    ]
    payload["plans"] = (
        [
            _row(p)
            for p in (
                await session.execute(select(Plan).where(Plan.diagnosis_id.in_(diagnosis_ids)))
            ).scalars()
        ]
        if diagnosis_ids
        else []
    )
    path.write_text(json.dumps(payload, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
    return path


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true", help="确认执行删除")
    parser.add_argument("--title", help="额外按标题精确匹配删除（兼容早期测试数据）")
    parser.add_argument("--like", help="额外按标题 LIKE 匹配（如 reaper-%%，注意转义）")
    args = parser.parse_args()

    async with session_scope() as session:
        condition = Incident.dedup_key.like("it-%")
        if args.title:
            condition = condition | (Incident.title == args.title)
        if args.like:
            condition = condition | Incident.title.like(args.like)
        ids = list((await session.execute(select(Incident.id).where(condition))).scalars())
        print(f"待清理工单：{len(ids)} 张")
        for inc_id in ids[:20]:
            print(f"  {inc_id}")
        if not ids:
            return 0
        if args.dry_run or not args.yes:
            print("（dry-run / 未加 --yes，不删除）")
            return 0

        backup = await _backup(session, ids)
        print(f"已备份到 {backup}")

        alert_ids = list(
            (
                await session.execute(
                    select(IncidentAlert.alert_id).where(IncidentAlert.incident_id.in_(ids))
                )
            ).scalars()
        )
        await session.execute(delete(IncidentAlert).where(IncidentAlert.incident_id.in_(ids)))
        await session.execute(delete(Incident).where(Incident.id.in_(ids)))
        if alert_ids:
            await session.execute(delete(Alert).where(Alert.id.in_(alert_ids)))
        test_users = await session.execute(
            delete(User).where(User.name.like("t\\_%", escape="\\")).returning(User.name)
        )
        removed_users = [row[0] for row in test_users]
        print(f"已删除 {len(ids)} 张测试工单、{len(alert_ids)} 条关联告警、{len(removed_users)} 个测试用户")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
