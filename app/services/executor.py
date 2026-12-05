"""执行器（设计文档 6.7）：幂等、快照、顺序执行、失败回滚。

几条硬规则：
1. **执行类工具不重试**——重试会放大副作用（网关层已保证）；
2. **每个动作一行 executions**，唯一键 `sha256(incident|plan|action_index|target|params|attempt_no)`，
   同一事件重放直接 skipped，人工重试才会 attempt+1；
3. **执行前拍快照**，失败按快照回滚已成功的动作；不可回滚的动作明确标记，不假装回滚成功；
4. 回滚失败 → `ESCALATED`，**不自动重试执行**；
5. 低风险方案允许从 `PROPOSED` 自动放行；中高风险必须先 `approved` 且令牌校验通过。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models import Diagnosis, Execution, Incident, Plan
from app.services import audit, notify, tools
from app.services import repository as repo
from app.services.approvals import check_token
from app.services.states import EXECUTION_STATUS

log = get_logger("app.services.executor")


class ExecutionError(RuntimeError):
    """执行前置条件不满足（状态不对、令牌无效）。"""


class TokenInvalid(ExecutionError):
    """审批令牌无效：过期、被篡改，或批准后方案被改过。"""


@dataclass(slots=True)
class ActionResult:
    action_index: int
    tool: str
    target: str
    status: str
    idempotency_key: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ExecutionReport:
    plan_id: str
    incident_id: str
    state: str
    executed: list[ActionResult] = field(default_factory=list)
    skipped: list[ActionResult] = field(default_factory=list)
    failed: list[ActionResult] = field(default_factory=list)
    rolled_back: list[ActionResult] = field(default_factory=list)
    unrecoverable: list[ActionResult] = field(default_factory=list)
    token_checked: bool = False
    attempt_no: int = 1

    def as_dict(self) -> dict[str, Any]:
        def rows(items: list[ActionResult]) -> list[dict[str, Any]]:
            return [
                {
                    "action_index": i.action_index,
                    "tool": i.tool,
                    "target": i.target,
                    "status": i.status,
                    "idempotency_key": i.idempotency_key,
                }
                for i in items
            ]

        return {
            "plan_id": self.plan_id,
            "incident_id": self.incident_id,
            "state": self.state,
            "attempt_no": self.attempt_no,
            "token_checked": self.token_checked,
            "executed": rows(self.executed),
            "skipped": rows(self.skipped),
            "failed": rows(self.failed),
            "rolled_back": rows(self.rolled_back),
            "unrecoverable": rows(self.unrecoverable),
        }


def idempotency_key(
    incident_id: Any, plan_id: Any, action_index: int, target: str, params: dict, attempt_no: int
) -> str:
    payload = {
        "incident": str(incident_id),
        "plan": str(plan_id),
        "index": action_index,
        "target": target,
        "params": params,
        "attempt": attempt_no,
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _snapshot(action: dict) -> dict[str, Any]:
    """执行前快照：真实环境应取副本数/配置/证书指纹；mock 记录目标当前状态。"""
    return {
        "captured_at": datetime.now(UTC).isoformat(),
        "target": action.get("target"),
        "tool": action.get("tool"),
        "pre_state": {"status": "running", "note": "mock snapshot"},
    }


async def _existing(session: AsyncSession, key: str) -> Execution | None:
    return (
        await session.execute(select(Execution).where(Execution.idempotency_key == key))
    ).scalar_one_or_none()


async def _record(
    session: AsyncSession,
    *,
    plan_id: uuid.UUID,
    action_index: int,
    action: dict,
    key: str,
    status: str,
    trace_id: str | None,
    result: dict | None = None,
) -> Execution:
    row = Execution(
        plan_id=plan_id,
        action_index=action_index,
        idempotency_key=key,
        target=action.get("target"),
        status=status,
        snapshot=_snapshot(action),
        result=result or {},
        started_at=datetime.now(UTC),
        trace_id=trace_id,
    )
    session.add(row)
    await session.flush()
    return row


async def execute_plan(
    session: AsyncSession,
    plan_id: uuid.UUID,
    *,
    token: str | None = None,
    attempt_no: int = 1,
    trace_id: str | None = None,
) -> ExecutionReport:
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise ExecutionError(f"方案 {plan_id} 不存在")
    diagnosis = await session.get(Diagnosis, plan.diagnosis_id)
    if diagnosis is None:
        raise ExecutionError(f"方案 {plan_id} 缺少诊断记录")
    incident = await session.get(Incident, diagnosis.incident_id)
    if incident is None:
        raise ExecutionError(f"方案 {plan_id} 缺少工单")

    trace_id = trace_id or incident.trace_id
    report = ExecutionReport(
        plan_id=str(plan_id), incident_id=str(incident.id), state=incident.state, attempt_no=attempt_no
    )

    if incident.state == "PROPOSED":
        if plan.risk_level != "low":
            raise ExecutionError(f"中高风险方案必须先审批，当前工单状态 {incident.state}")
        await repo.transition(session, incident.id, "risk_low", {"plan_id": str(plan_id)})
        report.token_checked = True  # 低风险不需要令牌
    elif incident.state == "EXECUTING":
        if plan.status != "approved":
            raise ExecutionError(f"方案状态是 {plan.status}，未通过审批不能执行")
        if not token:
            raise TokenInvalid("缺少审批令牌")
        if not await check_token(session, token, plan):
            raise TokenInvalid("审批令牌无效：过期，或批准后动作已被修改")
        report.token_checked = True
    else:
        raise ExecutionError(f"工单状态 {incident.state} 不能执行")

    report.state = incident.state
    order = list(enumerate(plan.actions))
    succeeded: list[tuple[int, dict]] = []

    await audit.write(
        session,
        actor=audit.ACTOR_SYSTEM,
        action=audit.ACTION_EXECUTION_STARTED,
        object_type="plan",
        object_id=plan_id,
        after=audit.snapshot(actions=len(order), attempt_no=attempt_no, risk=plan.risk_level),
        reason=f"开始执行方案（{plan.risk_level} 风险，{len(order)} 个动作）",
        trace_id=trace_id,
    )

    failed = False
    exec_rows: dict[int, Execution] = {}
    for index, action in order:
        tool_name = str(action.get("tool") or "")
        target = str(action.get("target") or "")
        params = action.get("params") or {}
        key = idempotency_key(incident.id, plan_id, index, target, params, attempt_no)

        existing = await _existing(session, key)
        if existing is not None and existing.status in ("succeeded", "skipped", "rolled_back"):
            report.skipped.append(
                ActionResult(index, tool_name, target, "skipped", key, {"reason": existing.status})
            )
            continue

        row = await _record(
            session,
            plan_id=plan_id,
            action_index=index,
            action=action,
            key=key,
            status="running",
            trace_id=trace_id,
        )
        result = await tools.execute_action(action=tool_name, target=target, params=params, token=token)
        if result.ok:
            row.status = "succeeded"
            row.result = dict(result.data)
            row.finished_at = datetime.now(UTC)
            exec_rows[index] = row
            succeeded.append((index, action))
            report.executed.append(ActionResult(index, tool_name, target, "succeeded", key, result.data))
            await audit.write(
                session,
                actor=audit.ACTOR_SYSTEM,
                action=audit.ACTION_EXECUTION_SUCCEEDED,
                object_type="execution",
                object_id=row.id,
                after=audit.snapshot(status="succeeded", target=target, tool=tool_name),
                reason=f"动作 {index} 执行成功",
                trace_id=trace_id,
            )
            continue

        row.status = "failed"
        row.result = {"error": result.error}
        row.finished_at = datetime.now(UTC)
        report.failed.append(ActionResult(index, tool_name, target, "failed", key, result.error or {}))
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_EXECUTION_FAILED,
            object_type="execution",
            object_id=row.id,
            after=audit.snapshot(status="failed", target=target, tool=tool_name),
            reason=f"动作 {index} 执行失败：{result.error}",
            trace_id=trace_id,
        )
        failed = True
        break

    if not failed:
        await repo.transition(
            session, incident.id, "exec_ok", {"plan_id": str(plan_id), "attempt_no": attempt_no}
        )
        report.state = incident.state
        return report

    # 失败：进入回滚
    await repo.transition(
        session, incident.id, "exec_fail", {"plan_id": str(plan_id), "attempt_no": attempt_no}
    )
    report.state = incident.state
    await audit.write(
        session,
        actor=audit.ACTOR_SYSTEM,
        action=audit.ACTION_ROLLBACK_STARTED,
        object_type="incident",
        object_id=incident.id,
        after=audit.snapshot(state=incident.state, to_rollback=len(succeeded)),
        reason="执行失败，回滚已成功的动作（逆序）",
        trace_id=trace_id,
    )

    rollback_failed = False
    for index, action in reversed(succeeded):
        tool_name = str(action.get("tool") or "")
        # 动作自带 rollback 声明（policy 在落库时写入）；缺省回退到工具表
        back_tool = action.get("rollback", tools.ROLLBACK_TOOL.get(tool_name))
        item = ActionResult(index, tool_name, str(action.get("target") or ""), "succeeded", "")
        row = exec_rows.get(index)
        if back_tool is None:
            if row is not None:
                row.result = {**(row.result or {}), "rollback": "unrecoverable"}
            report.unrecoverable.append(item)
            continue
        rollback_result = await tools.execute_action(
            action=f"rollback:{back_tool}",
            target=str(action.get("target") or ""),
            params=action.get("params") or {},
            token=None,
        )
        if rollback_result.ok:
            if row is not None:
                row.status = "rolled_back"
                row.result = {**(row.result or {}), "rollback": "ok", "rollback_tool": back_tool}
            report.rolled_back.append(item)
        else:
            if row is not None:
                row.result = {
                    **(row.result or {}),
                    "rollback": "failed",
                    "rollback_error": rollback_result.error,
                }
            rollback_failed = True
            report.failed.append(item)

    await audit.write(
        session,
        actor=audit.ACTOR_SYSTEM,
        action=audit.ACTION_ROLLBACK_FINISHED,
        object_type="incident",
        object_id=incident.id,
        after=audit.snapshot(
            rolled_back=len(report.rolled_back),
            unrecoverable=len(report.unrecoverable),
            failed=rollback_failed,
        ),
        reason="回滚结束",
        trace_id=trace_id,
    )
    if rollback_failed:
        await repo.transition(session, incident.id, "rollback_fail", {"plan_id": str(plan_id)})
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_INCIDENT_ESCALATED,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(state="ESCALATED", reason="rollback_failed"),
            reason="回滚失败，升级人工（不自动重试执行）",
            trace_id=trace_id,
        )
        # 通知是旁路：失败不影响处置流程
        sent = await notify.send(
            "rollback_failed",
            "回滚失败，需要人工介入",
            {"incident_id": str(incident.id), "plan_id": str(plan_id), "trace_id": trace_id},
        )
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_NOTIFY_SENT,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(sent=sent.sent, channel=sent.channel),
            reason=f"回滚失败通知（{sent.channel}）",
            trace_id=trace_id,
        )
    else:
        await repo.transition(session, incident.id, "rollback_ok", {"plan_id": str(plan_id)})
        await audit.write(
            session,
            actor=audit.ACTOR_SYSTEM,
            action=audit.ACTION_INCIDENT_ROLLED_BACK,
            object_type="incident",
            object_id=incident.id,
            after=audit.snapshot(state="ROLLED_BACK", rolled_back=len(report.rolled_back)),
            reason="回滚完成，已回到执行前状态",
            trace_id=trace_id,
        )
    report.state = incident.state
    return report


__all__ = [
    "EXECUTION_STATUS",
    "ExecutionError",
    "ExecutionReport",
    "TokenInvalid",
    "execute_plan",
    "idempotency_key",
]
