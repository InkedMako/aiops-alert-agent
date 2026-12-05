"""动作策略测试：白名单、风险分级、参数裁剪。

重点：风险等级来自工具表而不是模型自述，重启类动作必须是 high（设计文档 6.6）。
"""

from __future__ import annotations

import pytest

from app.services.policy import (
    TOOL_RISK,
    ActionInvalid,
    normalize_actions,
    plan_risk,
    risk_of,
)


def test_restart_is_high():
    assert risk_of("restart_pod") == "high"
    assert risk_of("restart_service") == "high"
    assert risk_of("cleanup_logs") == "low"


def test_unknown_tool_defaults_high():
    # 表外工具不会被放过：风险按 high 处理，且 normalize 会拒绝
    assert risk_of("rm_rf_everything") == "high"


def test_plan_risk_takes_max():
    assert plan_risk([]) == "low"
    assert plan_risk(["cleanup_logs"]) == "low"
    assert plan_risk(["cleanup_logs", "scale_out"]) == "medium"
    assert plan_risk(["cleanup_logs", "scale_out", "restart_pod"]) == "high"


def test_normalize_actions_keeps_allowlisted_params():
    actions = normalize_actions(
        [
            {
                "tool": "cleanup_logs",
                "target": "order-api",
                "params": {"reason": "释放磁盘", "keep_last": 3, "evil": "rm -rf /"},
            }
        ]
    )
    assert actions[0]["tool"] == "cleanup_logs"
    assert actions[0]["risk"] == "low"
    assert set(actions[0]["params"]) == {"reason", "keep_last"}


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        "cleanup_logs",
        [{"tool": "drop_database", "target": "db-01"}],
        [{"tool": "cleanup_logs"}],
        [{"tool": "cleanup_logs", "target": "x", "params": "not-a-dict"}],
        ["cleanup_logs"],
    ],
)
def test_normalize_actions_rejects_bad_input(raw):
    with pytest.raises(ActionInvalid):
        normalize_actions(raw)


def test_noop_needs_no_target():
    actions = normalize_actions([{"tool": "noop"}])
    assert actions[0]["target"] == "n/a"
    assert actions[0]["risk"] == "low"


def test_every_tool_has_a_risk_level():
    assert set(TOOL_RISK.values()) <= {"low", "medium", "high"}
