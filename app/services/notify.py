"""通知通道：把"需要人立刻知道"的事件送出去。

设计取舍：
- **默认不联网**。`ALERT_NOTIFY_WEBHOOK` 为空时只写日志 + 审计（demo/本地默认）；
- 配了 webhook（钉钉/飞书/企业微信的机器人地址）就 POST 一个 JSON 过去，失败只记日志，
  **绝不让通知失败反过来影响处置流程**——通知是旁路，不是关键路径；
- 返回 `NotificationResult` 而不是抛异常，调用方据此写审计。

真实环境可以在这里换成短信/电话/工单系统，接口不变。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger("app.services.notify")


@dataclass(slots=True)
class NotificationResult:
    sent: bool
    channel: str
    reason: str | None = None


def build_payload(event: str, title: str, detail: dict[str, Any]) -> dict[str, Any]:
    """统一的通知 payload；钉钉/飞书都接受这种 text 结构（各自可再适配）。"""
    lines = [f"[{event}] {title}"]
    for key, value in detail.items():
        lines.append(f"- {key}: {value}")
    return {
        "msgtype": "text",
        "text": {"content": "\n".join(lines)},
        "event": event,
        "detail": detail,
    }


async def send(event: str, title: str, detail: dict[str, Any] | None = None) -> NotificationResult:
    """发送通知；未配置通道时只记日志。"""
    detail = detail or {}
    payload = build_payload(event, title, detail)
    webhook = (getattr(get_settings(), "alert_notify_webhook", "") or "").strip()

    if not webhook:
        log.warning("notify_skipped", notify_event=event, title=title, reason="alert_notify_webhook 未配置")
        return NotificationResult(False, "log", "webhook 未配置")

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(webhook, json=payload)
        if resp.status_code >= 400:
            log.warning("notify_http_error", notify_event=event, status=resp.status_code)
            return NotificationResult(False, "webhook", f"HTTP {resp.status_code}")
    except httpx.HTTPError as exc:
        log.warning("notify_failed", notify_event=event, error=str(exc))
        return NotificationResult(False, "webhook", str(exc))

    log.info("notify_sent", notify_event=event, title=title)
    return NotificationResult(True, "webhook")
