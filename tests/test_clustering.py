"""聚类规则：指标族、症状抑制、服务拓扑（纯函数，不需数据库）。"""

from __future__ import annotations

from app.services import clustering


def test_metric_family_groups_by_domain():
    assert clustering.metric_family("NodeFilesystemSpaceFillingUp") == "disk"
    assert clustering.metric_family("DiskWriteErrors") == "disk"
    assert clustering.metric_family("UpstreamFromDBTimeouts") == "network"
    assert clustering.metric_family("CertExpiringSoon") == "cert"
    assert clustering.metric_family("QueueBacklog") == "queue"


def test_unknown_alert_is_its_own_family():
    assert clustering.metric_family("WeirdCustomAlert") == "weirdcustomalert"
    assert clustering.metric_family("WeirdCustomAlert") != clustering.metric_family("OtherAlert")


def test_symptom_map_loaded_from_config():
    assert clustering.symptom_map()["DiskFull"] == "NodeFilesystemSpaceFillingUp"
    assert clustering.symptom_map()["UpstreamFromDBTimeouts"] == "DiskWriteErrors"


def test_suppressed_by_requires_same_service():
    present = {("db-01", "DiskWriteErrors")}
    assert clustering.suppressed_by("UpstreamFromDBTimeouts", "db-01", present) == "DiskWriteErrors"
    # 别的服务有同名根因，不能跨服务抑制
    assert clustering.suppressed_by("UpstreamFromDBTimeouts", "order-api", present) is None
    # 根因不在本批 → 不抑制
    assert clustering.suppressed_by("UpstreamFromDBTimeouts", "db-01", set()) is None
    # 自己不能抑制自己
    assert clustering.suppressed_by("DiskWriteErrors", "db-01", {("db-01", "DiskWriteErrors")}) is None


def test_topology_upstream_lookup():
    assert clustering.upstream_of("pay-api", {"order-api", "pay-api"}) == "order-api"
    assert clustering.upstream_of("order-api", {"order-api", "pay-api"}) is None
    assert clustering.upstream_of("unknown-svc", {"order-api"}) is None
