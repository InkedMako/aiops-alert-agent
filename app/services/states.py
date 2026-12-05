"""事件工单状态机（设计文档 6.2）。

状态与转移表集中定义在这里，模型层（``app/models.py``）的表级 CHECK 约束、
状态推进服务、以及评测断言都从同一处取值，避免三份定义漂移。
"""

from __future__ import annotations

from typing import Final, NamedTuple

# 状态 → 是否终态
STATES: Final[dict[str, bool]] = {
    "RECEIVED": False,
    "DEDUPED": False,
    "DIAGNOSING": False,
    "PROPOSED": False,
    "AWAITING_APPROVAL": False,
    "EXECUTING": False,
    "VERIFYING": False,
    "ROLLING_BACK": False,
    "RESOLVED": True,
    "ESCALATED": True,
    "DEGRADED": False,
    "ROLLED_BACK": True,
}

TERMINAL_STATES: Final[frozenset[str]] = frozenset(s for s, t in STATES.items() if t)
NON_TERMINAL_STATES: Final[frozenset[str]] = frozenset(STATES) - TERMINAL_STATES

RISK_LEVELS: Final[tuple[str, ...]] = ("low", "medium", "high")
EXECUTION_STATUS: Final[tuple[str, ...]] = (
    "pending",
    "running",
    "succeeded",
    "failed",
    "rolled_back",
    "skipped",
)


class Transition(NamedTuple):
    """转移表的一行。"""

    from_state: str
    event: str
    to_state: str
    note: str = ""


#: 显式转移表：与文档 6.2 表格逐行对应（"任意非终态"用 ``*`` 表示）
TRANSITIONS: Final[tuple[Transition, ...]] = (
    Transition("RECEIVED", "alert_received", "DEDUPED", "算指纹、查重"),
    Transition("DEDUPED", "dedup_done", "DIAGNOSING", "建工单、入诊断队列"),
    Transition("DIAGNOSING", "diagnosis_ok", "PROPOSED", "存诊断、生成方案、分级"),
    Transition("DIAGNOSING", "model_timeout/invalid_output", "DEGRADED", "重试耗尽后生成规则建议"),
    Transition("DEGRADED", "escalate", "ESCALATED", "转人工"),
    Transition("PROPOSED", "risk_low", "EXECUTING", "自动放行"),
    Transition("PROPOSED", "risk_medium_or_high", "AWAITING_APPROVAL", "创建审批单"),
    Transition("AWAITING_APPROVAL", "approved", "EXECUTING", "校验审批令牌"),
    Transition("AWAITING_APPROVAL", "rejected_or_timeout", "ESCALATED", "记录理由、通知"),
    Transition("EXECUTING", "exec_ok", "VERIFYING", "存结果与快照"),
    Transition("EXECUTING", "exec_fail", "ROLLING_BACK", "触发回滚"),
    Transition("VERIFYING", "healthy", "RESOLVED", "关闭工单、生成复盘"),
    Transition("VERIFYING", "not_healthy", "ESCALATED", "升级，不自动重试"),
    Transition("ROLLING_BACK", "rollback_ok", "ROLLED_BACK", "记录回滚结果"),
    Transition("ROLLING_BACK", "rollback_fail", "ESCALATED", "页面告警 + 通知"),
    Transition("*", "manual_takeover", "ESCALATED", "记录操作人与原因"),
    Transition("*", "alerts_resolved", "RESOLVED", "关联告警全部恢复；有执行动作时还需 verify 通过"),
)

#: (from_state, event) → to_state 的快速索引（``*`` 为通配来源）
_TABLE: Final[dict[tuple[str, str], str]] = {(t.from_state, t.event): t.to_state for t in TRANSITIONS}


def target_state(from_state: str, event: str) -> str | None:
    """返回转移后的状态；不允许的转移返回 ``None``（调用方据此拒绝并记审计）。"""
    if from_state in TERMINAL_STATES:
        return None
    hit = _TABLE.get((from_state, event))
    if hit is not None:
        return hit
    return _TABLE.get(("*", event))


def is_valid_transition(from_state: str, event: str) -> bool:
    return target_state(from_state, event) is not None
