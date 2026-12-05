"""动作策略：工具白名单 + 风险分级。

风险分级**不能由模型自报**——模型说"这个重启是低风险"不算数。这里按"动作 → 风险"
的静态表计算，方案整体风险取所有动作的最大值。设计文档 6.6 的原话是「重启=high」，
所以 ``restart_*`` 一律 high，A02/A06 的风险也就自然是 high。

白名单同时是执行侧的安全边界：模型给出表外的工具，直接判为非法输出。
"""

from __future__ import annotations

import hashlib
import json
from typing import Final

from app.services.tools import ROLLBACK_TOOL

#: 工具名 → 风险等级。新增工具必须同时在这里登记，否则模型输出会被拒绝
TOOL_RISK: Final[dict[str, str]] = {
    "noop": "low",
    "cleanup_logs": "low",
    "flush_cache": "low",
    "clear_disk": "medium",
    "scale_out": "medium",
    "restart_pod": "high",
    "restart_service": "high",
    "rollback_release": "high",
}

_RISK_ORDER: Final[dict[str, int]] = {"low": 0, "medium": 1, "high": 2}

#: 允许模型引用的动作参数键（其余键丢弃并记录，防止把任意命令透传到执行器）
ALLOWED_PARAM_KEYS: Final[frozenset[str]] = frozenset(
    {"reason", "target_path", "replicas", "release_id", "pod", "command_hint", "keep_last"}
)


class ActionInvalid(ValueError):
    """动作不合法：工具不在白名单、参数形状不对、缺 target。"""


def risk_of(tool: str) -> str:
    return TOOL_RISK.get(tool, "high")


def plan_risk(tools: list[str]) -> str:
    """方案风险 = 所有动作里最高的那个；空动作按 low 处理（不会被执行）。"""
    if not tools:
        return "low"
    worst = max((risk_of(t) for t in tools), key=lambda r: _RISK_ORDER[r])
    return worst


def normalize_actions(raw: object) -> list[dict]:
    """校验并归一化模型给出的 actions，返回可直接入库的列表。

    拒绝的情况：不是 list、元素不是 dict、工具不在白名单、缺 target（noop 除外）。
    """
    if not isinstance(raw, list) or not raw:
        raise ActionInvalid("actions 必须是非空数组")
    normalized: list[dict] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ActionInvalid(f"actions[{idx}] 不是对象")
        tool = str(item.get("tool") or "").strip()
        if tool not in TOOL_RISK:
            raise ActionInvalid(f"actions[{idx}] 工具 {tool!r} 不在白名单 {sorted(TOOL_RISK)}")
        target = item.get("target")
        target = str(target).strip() if target is not None else ""
        if not target and tool != "noop":
            raise ActionInvalid(f"actions[{idx}] ({tool}) 缺少 target")
        params_in = item.get("params") or {}
        if not isinstance(params_in, dict):
            raise ActionInvalid(f"actions[{idx}] params 必须是对象")
        params = {k: v for k, v in params_in.items() if k in ALLOWED_PARAM_KEYS}
        normalized.append(
            {
                "tool": tool,
                "target": target or "n/a",
                "params": params,
                "risk": risk_of(tool),
                # 强制声明回滚方式：None 表示不可逆（执行器会标 unrecoverable，不假装回滚成功）
                "rollback": ROLLBACK_TOOL.get(tool),
            }
        )
    return normalized


def actions_hash(actions: list[dict]) -> str:
    """整单动作哈希：审批令牌绑定它，方案一改哈希就变，旧令牌作废。

    只取执行语义字段（tool/target/params），不含 risk —— risk 是本地算的展示字段，
    模型或人工改它不应该导致"审批作废"，但改动作本身必须作废。
    """
    canonical = [
        {
            "tool": str(a.get("tool") or ""),
            "target": str(a.get("target") or ""),
            "params": a.get("params") or {},
        }
        for a in actions
    ]
    blob = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def required_approvals(risk_level: str) -> int:
    """高风险要两人复核，中低风险一人即可（文档 6.6）。"""
    return 2 if risk_level == "high" else 1
