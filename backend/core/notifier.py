from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx

from backend.core.config import WebhookConfig
from backend.core.schema import AlertEvent, AlertLevel

logger = logging.getLogger(__name__)
_suppress_webhook_request_log: ContextVar[bool] = ContextVar("suppress_webhook_request_log", default=False)
for _logger_name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks"):
    logging.getLogger(_logger_name).addFilter(lambda _: not _suppress_webhook_request_log.get())


@contextmanager
def _private_request() -> Iterator[None]:
    suppression = _suppress_webhook_request_log.set(True)
    try:
        yield
    finally:
        _suppress_webhook_request_log.reset(suppression)


def _chat_payload(template: str, title: str, body: str) -> dict[str, Any] | None:
    tpl = template.lower()
    if tpl == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": f"### {title}\n{body}"}}
    if tpl == "dingtalk":
        return {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": f"### {title}\n\n{body}"},
        }
    if tpl == "feishu":
        return {"msg_type": "text", "content": {"text": f"{title}\n{body}"}}
    return None


def build_webhook_payload(
    template: str,
    event: AlertEvent,
    module_name: str,
) -> dict[str, Any]:
    """根据预置模板构造标准 Webhook JSON 负载。"""
    level_text = {
        AlertLevel.OK: "恢复正常",
        AlertLevel.WARN: "预警",
        AlertLevel.ERROR: "故障告警",
    }.get(event.level, event.level.value)

    title = f"[{level_text}] {module_name}"
    body = (
        f"模块: {module_name} ({event.module_id})\n"
        f"分类: {event.category.value}\n"
        f"级别: {level_text}\n"
        f"指纹: {event.fingerprint}\n"
        f"详情: {event.message}"
    )

    return _chat_payload(template, title, body) or {
        "event_type": "recovery" if event.level == AlertLevel.OK else "alert",
        "module_id": event.module_id,
        "module_name": module_name,
        "category": event.category.value,
        "level": event.level.value,
        "fingerprint": event.fingerprint,
        "message": event.message,
        "timestamp": event.created_at,
    }


def build_daily_report_payload(template: str, report_date: str, text: str) -> dict[str, Any]:
    title = f"业务监控日报 {report_date}"
    return _chat_payload(template, title, text.removeprefix(f"{title}\n")) or {
        "event_type": "daily_report",
        "date": report_date,
        "text": text,
    }


class WebhookNotifier:
    """异步通用 Webhook 推送器。"""

    def __init__(self, webhooks: list[WebhookConfig]) -> None:
        self.webhooks = [w for w in webhooks if w.enabled and w.url]
        self.report_channels = {
            hashlib.sha256(f"{wh.template.lower()}\0{wh.url}".encode()).hexdigest(): wh
            for wh in self.webhooks
        }

    async def send_alert(self, event: AlertEvent, module_name: str) -> int:
        """向所有已启用的 Webhook 通道投递通知，返回成功投递数。"""
        if not self.webhooks:
            return 0

        results = await asyncio.gather(
            *(self._send_one(wh, event, module_name) for wh in self.webhooks),
            return_exceptions=True,
        )
        return sum(1 for r in results if r is True)

    async def _send_one(self, wh: WebhookConfig, event: AlertEvent, module_name: str) -> bool:
        try:
            with _private_request():
                async with httpx.AsyncClient(timeout=wh.timeout_sec, trust_env=False) as client:
                    response = await client.post(wh.url, json=build_webhook_payload(wh.template, event, module_name))
                    response.raise_for_status()
            return True
        except Exception:
            logger.warning("Webhook delivery failed")
            return False

    async def send_daily_report(
        self, report_date: str, text: str, channels: set[str], on_success: Callable[[str], Awaitable[None]],
    ) -> int:
        async def deliver(channel: str) -> tuple[str, bool]:
            wh = self.report_channels[channel]
            payload = build_daily_report_payload(wh.template, report_date, text)
            return channel, await self._post_payload(wh, payload)

        deliveries = [asyncio.create_task(deliver(key)) for key in channels]
        sent = 0
        try:
            for delivery in asyncio.as_completed(deliveries):
                key, accepted = await delivery
                if accepted:
                    sent += 1
                    await on_success(key)
        finally:
            for delivery in deliveries:
                delivery.cancel()
            await asyncio.gather(*deliveries, return_exceptions=True)
        return sent

    @staticmethod
    async def _accepted(response: httpx.Response, template: str) -> bool:
        if not response.is_success:
            return False
        field = {"wecom": "errcode", "dingtalk": "errcode", "feishu": "code"}.get(template.lower())
        if field is None:
            return True
        await response.aread()
        receipt = response.json()
        if not isinstance(receipt, dict):
            return False
        code = receipt.get(field)
        if template.lower() == "feishu" and field not in receipt:
            code = receipt.get("StatusCode")
        return type(code) is int and code == 0

    async def _post_payload(self, wh: WebhookConfig, payload: dict[str, Any]) -> bool:
        try:
            request = httpx.Request("POST", wh.url, json=payload)
            with _private_request():
                async with asyncio.timeout(wh.timeout_sec):
                    async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
                        response = await transport.handle_async_request(request)
                        try:
                            if await self._accepted(response, wh.template):
                                return True
                        finally:
                            await response.aclose()
        except (httpx.HTTPError, httpx.InvalidURL, OSError, TimeoutError, ValueError):
            pass
        logger.warning("Webhook delivery failed")
        return False
