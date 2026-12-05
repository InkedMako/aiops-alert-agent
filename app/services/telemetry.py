"""取证：从场景夹具文件里取指标 / 日志 / 变更，并给出可追溯的证据 id。

这里的"证据"不是模型编的，也不是运行时随机造的：来源是 ``scenarios/*.json`` 里
预先标注的 ``mock`` 段（真实环境里对应 Prometheus / 日志系统 / 变更系统的查询结果）。
每条证据都算一个稳定 id（内容哈希），模型只能引用这些 id，评测脚本再按 id 回查原文，
所以"证据可追溯"是可验证的，而不是一句 prompt 要求。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.logging import get_logger
from app.services import tools

log = get_logger("app.services.telemetry")

SCENARIO_DIR = Path(__file__).resolve().parents[2] / "scenarios"


@dataclass(frozen=True, slots=True)
class Evidence:
    """一条证据：id 由内容哈希得到，同内容永远同 id。"""

    id: str
    source: str  # metrics / logs / changes / runbook
    service: str
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)
    scenario: str | None = None

    def as_prompt_line(self) -> str:
        return f"- [{self.id}] ({self.source}/{self.service}) {self.summary}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "service": self.service,
            "summary": self.summary,
            "detail": self.detail,
            "scenario": self.scenario,
        }


def evidence_id(source: str, service: str, payload: Any) -> str:
    """证据 id = ev-<sha1[:8]>，内容相同则 id 相同（可回查、可去重）。"""
    blob = json.dumps([source, service, payload], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "ev-" + hashlib.sha1(blob.encode("utf-8")).hexdigest()[:8]


def load_scenarios() -> list[dict]:
    if not SCENARIO_DIR.exists():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SCENARIO_DIR.glob("*.json"))]


def _summary_metrics(metrics: dict[str, Any]) -> str:
    parts = []
    for name, series in metrics.items():
        if isinstance(series, list) and series:
            arrow = " → ".join(str(v) for v in series[-3:])
            parts.append(f"{name}={arrow}")
        else:
            parts.append(f"{name}={series}")
    return "; ".join(parts)


async def collect_evidence(
    service: str,
    alertnames: list[str] | None = None,
    limit: int = 8,
) -> tuple[list[Evidence], str | None]:
    """通过工具网关取证，返回 (证据列表, 命中的场景 id)。

    找不到数据时返回空列表——不伪造证据，让上游走"证据不足"分支。
    工具失败（超时/未接入）也按"没有证据"处理，并在日志里留下失败原因。
    """
    names = set(alertnames or [])
    found: list[Evidence] = []
    scenario_id: str | None = None

    metrics_result = await tools.call("query_metrics", service=service)
    if metrics_result.ok:
        scenario_id = metrics_result.data.get("scenario") or scenario_id
        metrics = metrics_result.data.get("metrics") or {}
        if metrics:
            found.append(
                Evidence(
                    id=evidence_id("metrics", service, metrics),
                    source="metrics",
                    service=service,
                    summary=f"时序指标 {_summary_metrics(metrics)}",
                    detail={"metrics": metrics, "alertnames": sorted(names)},
                    scenario=scenario_id,
                )
            )

    logs_result = await tools.call("query_logs", service=service)
    if logs_result.ok:
        scenario_id = logs_result.data.get("scenario") or scenario_id
        for line in logs_result.data.get("lines") or []:
            found.append(
                Evidence(
                    id=evidence_id("logs", service, line),
                    source="logs",
                    service=service,
                    summary=f"日志片段: {line}",
                    detail={"line": line},
                    scenario=scenario_id,
                )
            )

    changes_result = await tools.call("query_changes", service=service)
    if changes_result.ok:
        scenario_id = changes_result.data.get("scenario") or scenario_id
        for change in changes_result.data.get("changes") or []:
            found.append(
                Evidence(
                    id=evidence_id("changes", service, change),
                    source="changes",
                    service=service,
                    summary=f"变更记录: {change}",
                    detail={"change": change},
                    scenario=scenario_id,
                )
            )

    if not found:
        log.warning(
            "evidence_empty",
            service=service,
            metrics_ok=metrics_result.ok,
            logs_ok=logs_result.ok,
            changes_ok=changes_result.ok,
            metrics_error=metrics_result.error,
            logs_error=logs_result.error,
        )
        return [], None

    return found[:limit], scenario_id
