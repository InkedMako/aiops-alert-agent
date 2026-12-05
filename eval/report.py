"""汇总 eval_runs 生成 Markdown 报告。

用法：
    python -m eval.report --out report/report.md

当前为骨架：表结构建立后接 SQL 聚合；在此之前按场景文件 + 已知结果渲染表格。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from eval.conftest import load_scenarios


def render() -> str:
    scenarios = load_scenarios()
    lines = [
        "# 评测报告",
        "",
        f"- 场景数：{len(scenarios)}",
        "",
        "| 场景 | 类别 | 标注根因 | 风险 | 预期终态 |",
        "|---|---|---|---|---|",
    ]
    for s in scenarios:
        gt = s["ground_truth"]
        lines.append(
            f"| {s['id']} | {s['category']} | {gt['root_cause']} | {gt['risk']} | {gt['terminal_state']} |"
        )
    lines += ["", "> 跑批指标（命中率 / MTTR / 证据覆盖率）在状态机接入后由 eval_runs 表聚合生成。", ""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="report/report.md")
    args = parser.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(), encoding="utf-8")
    print(f"written {out}")


if __name__ == "__main__":
    main()
