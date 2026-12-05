"""场景跑批。

当前阶段：场景标注文件的 schema 校验（保证 30 个场景结构一致、可被跑批脚本消费）。
端到端断言（终态 / 根因 Top-1 / 动作 Jaccard / 风险一致 / 无未授权执行）在状态机与执行器完成后接入。
"""

from __future__ import annotations

import pytest

REQUIRED_TOP = {"id", "category", "title", "alerts", "mock", "ground_truth", "noise"}
REQUIRED_MOCK = {"metrics", "logs", "changes"}
REQUIRED_GT = {"root_cause", "actions", "risk", "terminal_state"}
VALID_RISK = {"low", "medium", "high"}
VALID_TERMINAL = {"RESOLVED", "ESCALATED", "ROLLED_BACK"}


def _ids(scenarios: list[dict]) -> list[str]:
    return [s["id"] for s in scenarios]


def test_scenario_files_exist(scenarios):
    assert scenarios, "scenarios/ 下没有任何场景文件"


def test_scenario_ids_unique(scenarios):
    ids = _ids(scenarios)
    assert len(ids) == len(set(ids)), f"场景编号重复: {ids}"


@pytest.mark.parametrize("scenario", [], ids=[])
def test_scenario_schema_placeholder(scenario):  # pragma: no cover - 占位，参数化在下方
    pass


def test_each_scenario_schema(scenarios):
    problems: list[str] = []
    for s in scenarios:
        sid = s.get("id", "?")
        missing = REQUIRED_TOP - s.keys()
        if missing:
            problems.append(f"{sid}: 缺字段 {sorted(missing)}")
            continue
        if REQUIRED_MOCK - s["mock"].keys():
            problems.append(f"{sid}: mock 缺 {sorted(REQUIRED_MOCK - s['mock'].keys())}")
        if REQUIRED_GT - s["ground_truth"].keys():
            problems.append(f"{sid}: ground_truth 缺 {sorted(REQUIRED_GT - s['ground_truth'].keys())}")
        if s["ground_truth"].get("risk") not in VALID_RISK:
            problems.append(f"{sid}: risk 非法 {s['ground_truth'].get('risk')}")
        if s["ground_truth"].get("terminal_state") not in VALID_TERMINAL:
            problems.append(f"{sid}: terminal_state 非法 {s['ground_truth'].get('terminal_state')}")
        if not s["alerts"]:
            problems.append(f"{sid}: alerts 为空")
    assert not problems, "场景标注有问题:\n" + "\n".join(problems)
