"""告警聚类规则：指标族、症状抑制、服务拓扑。

这块补的是设计文档 6.1 的三层去重里"时间窗级要同指标族"和"拓扑级"，以及抑制规则。
三类知识都用可审查的配置文件提供（``config/`` 下），真实环境换 CMDB / 手册即可。

为什么要有"指标族"：只有"同服务 + 同指标族"才允许时间窗合并。
否则同一台机器上"磁盘满"和"证书过期"会被硬并成一张工单——那是两类故障。
跨族合并只走两条明确的路：症状规则（symptom_of）和服务拓扑（topology）。
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Final

import yaml

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"

#: 告警名里的指标族关键词 → 族名。按顺序匹配，先命中先算。
#: 没命中的告警名自成一族（等于"不跨族合并"），这是保守且安全的选择。
_FAMILY_RULES: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"disk|filesystem|inode|logrotate|smart", re.IGNORECASE), "disk"),
    (re.compile(r"memory|oom|heap|gc", re.IGNORECASE), "memory"),
    (re.compile(r"cpu|throttl|load", re.IGNORECASE), "cpu"),
    (re.compile(r"network|dns|tcp|latency|timeout|packet", re.IGNORECASE), "network"),
    (re.compile(r"db|postgres|mysql|connpool|wal|replication", re.IGNORECASE), "db"),
    (re.compile(r"queue|backlog|kafka|redis", re.IGNORECASE), "queue"),
    (re.compile(r"cert|tls|ssl|expire", re.IGNORECASE), "cert"),
    (re.compile(r"deploy|release|config|rollback|version", re.IGNORECASE), "change"),
)


def metric_family(alertname: str) -> str:
    """把告警名归到指标族；归不进去就用告警名本身（= 不与其他告警合并）。"""
    for pattern, family in _FAMILY_RULES:
        if pattern.search(alertname):
            return family
    return alertname.lower()


def _load_yaml(name: str) -> dict:
    path = CONFIG_DIR / name
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=1)
def symptom_map() -> dict[str, str]:
    """症状告警名 → 根因告警名。"""
    return {str(k): str(v) for k, v in _load_yaml("symptom_of.yaml").items()}


@lru_cache(maxsize=1)
def topology() -> dict[str, list[str]]:
    """服务 → 上游服务列表（mock CMDB）。"""
    return {str(k): [str(x) for x in (v or [])] for k, v in _load_yaml("topology.yaml").items()}


def suppressed_by(alertname: str, service: str, present: set[tuple[str, str]]) -> str | None:
    """如果 alertname 是**同一服务**上某个已出现告警的已知症状，返回那个根因告警名。

    抑制必须限定在同一服务：order-api 的超时不能被 db-01 的磁盘告警抑制掉。
    """
    parent = symptom_map().get(alertname)
    if parent and (service, parent) in present and parent != alertname:
        return parent
    return None


def upstream_of(service: str, present_services: set[str]) -> str | None:
    """返回当前服务在依赖图里的、本批已出现的最近上游服务。"""
    for upstream in topology().get(service, []):
        if upstream in present_services and upstream != service:
            return upstream
    return None
