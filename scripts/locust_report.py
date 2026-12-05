"""把 Locust 的 ``*_stats.csv`` 汇总成一行一个接口的 Markdown 表。

Locust 控制台表格在 Windows 宽字符下会折行、也有 UTF-8 编码坑，落盘 CSV 再汇总更稳。

用法：
    .venv\\Scripts\\python.exe scripts\\locust_report.py report\\locust-50_stats.csv
    .venv\\Scripts\\python.exe scripts\\locust_report.py report\\locust-50_stats.csv report\\locust-100_stats.csv
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

_COLUMNS: list[tuple[str, str]] = [
    ("Request Count", "请求数"),
    ("Failure Count", "失败数"),
    ("Requests/s", "RPS"),
    ("Median Response Time", "P50(ms)"),
    ("95%", "P95(ms)"),
    ("99%", "P99(ms)"),
    ("Max Response Time", "Max(ms)"),
]


def _fmt(value: str) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(round(num, 1)) if num % 1 else str(int(num))


def summarize(path: Path) -> list[tuple[str, dict[str, str]]]:
    """返回该 CSV 里每个接口的 (run 名, 指标字典)。"""
    run = path.stem.replace("_stats", "")
    rows: list[tuple[str, dict[str, str]]] = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            if row.get("Name") == "Aggregated":
                continue
            rows.append((run, row))
    return rows


def render(rows: list[tuple[str, dict[str, str]]]) -> str:
    head = "| 运行 | 接口 | " + " | ".join(label for _, label in _COLUMNS) + " |"
    sep = "|---" * (len(_COLUMNS) + 2) + "|"
    lines = [head, sep]
    for run, row in rows:
        cells = [run, row.get("Name", "")] + [_fmt(row[key]) for key, _ in _COLUMNS]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    paths = [Path(a) for a in argv[1:]]
    if not paths:
        print(__doc__)
        return 2
    missing = [str(p) for p in paths if not p.exists()]
    if missing:
        print(f"找不到文件: {', '.join(missing)}")
        return 1
    rows: list[tuple[str, dict[str, str]]] = []
    for path in paths:
        rows.extend(summarize(path))
    print(render(rows))
    total_fail = sum(int(r["Failure Count"]) for _, r in rows)
    print(f"\n合计失败请求: {total_fail}")
    return 0 if total_fail == 0 else 3


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
