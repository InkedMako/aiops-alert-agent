"""压测入口：Locust 打告警接入 + 只读端点，验证队列与 P99。

用法：
    .venv\\Scripts\\locust.exe -f locustfile.py --host http://127.0.0.1:8090
无 UI 跑 30 秒、50 并发：
    .venv\\Scripts\\locust.exe -f locustfile.py --host http://127.0.0.1:8090 \\
        --headless -u 50 -r 10 -t 30s --html report/locust.html
"""

from __future__ import annotations

import json
import random
import uuid

from locust import HttpUser, between, task

TOKEN = "dev-token"
SERVICES = ["order-api", "payment-api", "db-01", "cache-01"]
ALERTNAMES = ["DiskFull", "HighLatency", "DBConnPoolExhausted"]


def _payload() -> dict:
    """构造一组合法的 Alertmanager v4 通知体（含 1–3 条告警）。"""
    alerts = []
    for _ in range(random.randint(1, 3)):
        service = random.choice(SERVICES)
        alerts.append(
            {
                "status": "firing",
                "labels": {
                    "alertname": random.choice(ALERTNAMES),
                    "service": service,
                    "instance": f"{service}:9100",
                    "severity": random.choice(["warning", "critical"]),
                },
                "annotations": {"summary": f"{service} 出现异常"},
                "startsAt": "2026-11-27T00:00:00Z",
            }
        )
    return {"version": "4", "status": "firing", "groupKey": uuid.uuid4().hex, "alerts": alerts}


class AlertIngestUser(HttpUser):
    """主流量：告警接入。"""

    wait_time = between(0.1, 0.5)

    @task(8)
    def post_alerts(self) -> None:
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
            "X-Trace-Id": uuid.uuid4().hex,
        }
        with self.client.post(
            "/webhook/alertmanager",
            data=json.dumps(_payload()),
            headers=headers,
            name="POST /webhook/alertmanager",
            catch_response=True,
        ) as resp:
            # 202 才是预期；其他状态码标记失败便于在报告里定位
            if resp.status_code == 202:
                resp.success()
            else:
                resp.failure(f"unexpected status {resp.status_code}")


class ReadOnlyUser(HttpUser):
    """只读探活：确认压测期间进程与依赖没被拖垮。"""

    wait_time = between(1, 2)

    @task(1)
    def healthz(self) -> None:
        self.client.get("/healthz", name="GET /healthz")
