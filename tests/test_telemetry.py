"""取证测试：证据来自场景夹具，id 稳定且与内容绑定。"""

from __future__ import annotations

from app.services.telemetry import collect_evidence, evidence_id


async def test_collect_evidence_for_known_service():
    evidence, scenario = await collect_evidence("order-api", ["DiskUsageHigh"])
    assert scenario == "A01"
    assert len(evidence) >= 2, "F3 要求至少 2 条可追溯证据"
    sources = {e.source for e in evidence}
    assert "metrics" in sources
    assert "logs" in sources
    assert all(e.id.startswith("ev-") for e in evidence)
    assert len({e.id for e in evidence}) == len(evidence), "证据 id 不应重复"


async def test_evidence_is_stable_across_calls():
    first, _ = await collect_evidence("order-api")
    second, _ = await collect_evidence("order-api")
    assert [e.id for e in first] == [e.id for e in second]


async def test_unknown_service_returns_nothing():
    evidence, scenario = await collect_evidence("no-such-service")
    assert evidence == []
    assert scenario is None


def test_evidence_id_depends_on_content():
    a = evidence_id("logs", "order-api", "disk full")
    b = evidence_id("logs", "order-api", "disk empty")
    c = evidence_id("metrics", "order-api", "disk full")
    assert a != b
    assert a != c
    assert evidence_id("logs", "order-api", "disk full") == a


async def test_prompt_line_contains_id_and_source():
    evidence, _ = await collect_evidence("order-api")
    line = evidence[0].as_prompt_line()
    assert evidence[0].id in line
    assert evidence[0].source in line
