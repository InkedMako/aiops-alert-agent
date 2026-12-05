"""告警指纹与滑动窗口去重。

设计要点（与设计文档 6.1 一致）：
1. 指纹不含时间 —— 时间窗靠"查最近 N 秒内的主告警"实现，是滑动窗口，不是 floor(ts/N) 固定桶；
2. 只用稳定维度（service / cluster / instance），不把 pod 哈希等易变标签放进指纹；
3. 序列化必须带分隔符，避免 ("ab","c") 与 ("a","bc") 撞同一哈希。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

#: 稳定维度：只放不会因为重启/调度而变化的标签。
#: 刻意**不含** pod / job / container —— 它们会随发布变化，进了指纹就等于去重失效
#: （同一台机器的同一条告警会因为 pod 重建而被当成新告警）。
STABLE_LABEL_KEYS = ("service", "cluster", "instance", "namespace")
DEFAULT_WINDOW_S = 300


def _stable_labels(labels: dict[str, str]) -> dict[str, str]:
    return {k: labels[k] for k in STABLE_LABEL_KEYS if k in labels}


def alert_fingerprint(labels: dict[str, str], alertname: str | None = None) -> str:
    """指纹 = sha256(JSON[service, alertname, 稳定标签])，与时间无关。"""
    service = labels.get("service") or labels.get("job") or ""
    name = alertname or labels.get("alertname") or ""
    payload = [service, name, sorted(_stable_labels(labels).items())]
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ExistingIncident:
    """去重时需要的最小上下文：库里最近一次同 key 主告警的时间。"""

    incident_id: str
    created_ts: float


def dedup_decision(
    key: str,
    now_ts: float,
    existing: ExistingIncident | None,
    window_s: int = DEFAULT_WINDOW_S,
) -> tuple[str, str]:
    """返回 (动作, 原因)：动作 ∈ {"merge", "create"}。"""
    if existing is None:
        return "create", "no_existing"
    age = now_ts - existing.created_ts
    if age <= window_s:
        return "merge", f"within_window({age:.0f}s<={window_s}s)"
    return "create", f"window_expired({age:.0f}s>{window_s}s)"
