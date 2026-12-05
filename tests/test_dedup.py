from app.services.dedup import ExistingIncident, alert_fingerprint, dedup_decision

BASE = {"service": "order-api", "alertname": "DiskUsageHigh", "severity": "critical"}


def test_fingerprint_is_stable_and_order_independent():
    a = alert_fingerprint({"service": "order-api", "alertname": "DiskUsageHigh", "instance": "h1"})
    b = alert_fingerprint({"instance": "h1", "alertname": "DiskUsageHigh", "service": "order-api"})
    assert a == b


def test_fingerprint_ignores_volatile_labels():
    with_pod = alert_fingerprint({**BASE, "pod": "order-api-7d9f-abcde"})
    without_pod = alert_fingerprint(BASE)
    assert with_pod == without_pod


def test_fingerprint_separates_different_services():
    assert alert_fingerprint(BASE) != alert_fingerprint({**BASE, "service": "pay-api"})


def test_fingerprint_does_not_collide_on_concatenation():
    # ("ab","c") 与 ("a","bc") 拼接后相同，带分隔符的 JSON 必须区分开
    x = alert_fingerprint({"service": "ab", "instance": "c", "alertname": "N"})
    y = alert_fingerprint({"service": "a", "instance": "bc", "alertname": "N"})
    assert x != y


def test_dedup_window_is_sliding():
    key = "k"
    assert dedup_decision(key, 1000.0, None) == ("create", "no_existing")

    near = ExistingIncident("i1", 1000.0 - 299)
    assert dedup_decision(key, 1000.0, near)[0] == "merge"

    far = ExistingIncident("i2", 1000.0 - 301)
    assert dedup_decision(key, 1000.0, far)[0] == "create"
