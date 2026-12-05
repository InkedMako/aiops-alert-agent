"""异步任务（arq）。Windows 上 RQ 依赖 os.fork 不可用，故选 arq。

真跑时用 ``arq app.workers.diagnose.WorkerSettings``；FastAPI 内部用 BackgroundTasks
兜底（单进程演示够用），两者调用同一个 ``run_incident``，语义一致。
"""

from __future__ import annotations

import uuid
from typing import ClassVar

from app.core.logging import get_logger
from app.db import session_scope
from app.services.pipeline import run_incident

log = get_logger("app.workers.diagnose")


async def diagnose_incident(ctx: dict, incident_id: str) -> dict:
    """诊断任务：取证 → 模型 → 四道校验 → 写诊断与方案。"""
    trace_id = str((ctx or {}).get("trace_id") or incident_id)
    log.info("diagnose_task_started", incident_id=incident_id, trace_id=trace_id)
    async with session_scope() as session:
        result = await run_incident(session, uuid.UUID(str(incident_id)), trace_id)
    log.info("diagnose_task_finished", incident_id=incident_id, state=result.get("state"))
    return result


async def redis_settings():
    from arq.connections import RedisSettings

    from app.core.config import get_settings

    return RedisSettings.from_dsn(get_settings().redis_url)


class WorkerSettings:
    """``arq app.workers.diagnose.WorkerSettings`` 的入口。"""

    functions: ClassVar[list] = [diagnose_incident]
    max_tries: ClassVar[int] = 3
    job_timeout: ClassVar[int] = 300
    redis_settings: ClassVar = staticmethod(redis_settings)
