from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from backend.core.config import DailyReportConfig
from backend.core.notifier import WebhookNotifier
from backend.core.scheduler import MonitorScheduler
from backend.core.schema import GlobalStats, ModuleCategory, ModuleSnapshot, ModuleStatus
from backend.core.storage import AsyncStorage


logger = logging.getLogger(__name__)
_SENT_DATE_KEY = "daily_report:last_sent_date"
_DELIVERY_KEY = "daily_report:delivery"
_BEIJING = timezone(timedelta(hours=8))
_MODULE_LABELS = {"demo_finance_01": "演示数据 · 经营平台", "mock_agency_01": "演示数据 · 代理平台"}
_STATUS_LABELS = {
    ModuleStatus.OK: "正常",
    ModuleStatus.WARN: "预警",
    ModuleStatus.ERROR: "故障",
    ModuleStatus.AUTH_EXPIRED: "凭据失效",
    ModuleStatus.STALE: "数据过期",
}
_SERVER_WARNING_KEYS = {"cpu", "memory", "disk", "tcp_ms", "proxy_latency"}
_ALERT_LABELS = {
    "agency_metrics_partial": "部分经营指标缺数",
    "module_load_failed": "模块加载失败",
    "need_visit": "有用户需要回访",
    "expiring_soon": "有线路或账户即将到期",
    "low_coin_balance": "金币或平台币余额偏低",
    "balance_warn": "余额低于预警阈值",
    "ticket_warn": "待处理售后工单达到预警阈值",
    "auth_expired": "凭据失效",
    "status:auth_expired": "凭据失效",
    "resource_warn": "服务器资源达到预警阈值",
    "service_down": "服务器进程已停止",
    "ssh_host_key": "SSH 主机密钥校验失败",
    "ssh_timeout": "SSH 连接超时",
    "ssh_failed": "SSH 连接或采样失败",
    "ssh_auth_failed": "SSH 认证失败",
    "probe_unreachable": "服务器资源采集失败",
    "tcp_unreachable": "服务器 TCP 检查失败",
    "proxy_failed": "代理拨测失败",
    "proxy_high_latency": "代理拨测延迟过高",
    "proxy_timeout": "代理拨测超时",
    "poll_timeout": "模块采集超时",
    "poll_exception": "模块采集异常",
    "site_main_failed": "主站 HTTPS 检查异常",
    "http_timeout": "网站 HTTP 请求超时",
    "http_error": "网站请求异常",
    "status_mismatch": "网站返回异常 HTTP 状态",
    "ssl_error": "网站 TLS 证书检查异常",
    "ssl_warn": "网站 TLS 证书即将到期",
}
# Report labels and units are local. Never copy upstream names or arbitrary text into a webhook.
_REPORT_FIELDS = {
    "today_sales": ("今日总销量", "", 2),
    "today_commission": ("今日获得佣金", "元", 2),
    "today_points": ("今日获得积分", "积分", 2),
    "today_lines": ("今日开通线路", "条", 0),
    "commission_delta": ("总计佣金", "元", 2),
    "earnings_delta": ("累计收益", "金币", 2),
    "coin_income_delta": ("累计收入", "平台币", 2),
}
@dataclass(frozen=True)
class _BusinessMetric:
    platform: str
    metric: str
    value: str
    sample_note: str = ""


@dataclass(frozen=True)
class _FinanceRow:
    platform: str
    gateway_balance: str
    today_recharge: str
    month_recharge: str
    yesterday_recharge: str
    difference: str
    today_sample: str
    yesterday_sample: str


@dataclass(frozen=True)
class _ReportData:
    stats: GlobalStats
    snapshots: dict[str, ModuleSnapshot]
    today_metrics: list[_BusinessMetric]
    sample_deltas: list[_BusinessMetric]
    today_alert_count: int
    server_alert_count: int
    website_ok: int
    website_total: int
    finance_rows: list[_FinanceRow]


def _number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _amount(value: Any, unit: str = "", *, decimals: int = 2) -> str:
    number = _number(value)
    return f"{number:.{decimals}f}{unit}" if number is not None else "—"


def _send_result(ok: bool, sent_count: int, already_sent: bool, message: str) -> dict[str, Any]:
    return {"ok": ok, "sent_count": sent_count, "already_sent": already_sent, "message": message}


@dataclass
class _Delivery:
    day: str
    sent: set[str] = field(default_factory=set)
    attempts: int = 0
    next_try: float = 0
    legacy_complete: bool = False


class DailyReport:
    def __init__(
        self,
        config: DailyReportConfig,
        module_ids: list[str],
        storage: AsyncStorage,
        scheduler: MonitorScheduler,
        notifier: WebhookNotifier,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.config = config
        self.module_ids = module_ids
        self._module_labels = {
            module_id: _MODULE_LABELS.get(module_id, f"模块 {index}")
            for index, module_id in enumerate(module_ids, start=1)
        }
        self._finance_platforms: dict[str, str] = {}
        for module_id in module_ids:
            state = scheduler.get_state(module_id)
            if state is None:
                continue
            plugin = state.plugin
            if plugin.plugin_type == "demo_finance":
                self._finance_platforms[module_id] = self._module_labels[module_id]
        self.storage = storage
        self.scheduler = scheduler
        self.notifier = notifier
        self._now = now
        self._lock = asyncio.Lock()
        self._delivery: _Delivery | None = None

    async def _delivery_for(self, day: str) -> _Delivery:
        if self._delivery and self._delivery.day == day:
            return self._delivery
        raw = await self.storage.get_kv(_DELIVERY_KEY)
        stored = json.loads(raw) if raw else {}
        if stored.get("day") == day:
            state = _Delivery(day, set(stored["sent"]), stored["attempts"], stored["next_try"])
        else:
            state = _Delivery(day, legacy_complete=await self.storage.get_kv(_SENT_DATE_KEY) == day)
        self._delivery = state
        return state

    def _pending(self, delivery: _Delivery) -> set[str]:
        return set() if delivery.legacy_complete else self.notifier.report_channels.keys() - delivery.sent

    async def _store_delivery(self, delivery: _Delivery) -> None:
        await self.storage.set_kv(_DELIVERY_KEY, json.dumps({
            "day": delivery.day, "sent": sorted(delivery.sent),
            "attempts": delivery.attempts, "next_try": delivery.next_try,
        }))

    async def preview(self) -> dict[str, Any]:
        now = self._now()
        day = now.date().isoformat()
        webhook_count = len(self.notifier.report_channels)
        async with self._lock:
            delivery = await self._delivery_for(day)
            already_sent = delivery.legacy_complete or (webhook_count > 0 and not self._pending(delivery))
        start, end = self._day_bounds(now)
        data = await self._collect(start, end)
        return {
            "date": day,
            "text": self._render_text(day, data),
            "can_send": webhook_count > 0 and not already_sent,
            "already_sent": already_sent,
            "webhook_count": webhook_count,
            "report": await self._structured_report(data, start, end),
        }

    async def send(self) -> dict[str, Any]:
        async with self._lock:
            return await self._wait_delivery(self._now())

    async def _wait_delivery(self, now: datetime) -> dict[str, Any]:
        # Finish persisting accepted receipts even if the caller closes the window.
        task = asyncio.create_task(self._send_locked(now))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _send_locked(self, now: datetime) -> dict[str, Any]:
        day = now.date().isoformat()
        durable = True
        if not self.notifier.report_channels:
            return _send_result(False, 0, False, "没有已启用的 Webhook。")
        try:
            delivery = await self._delivery_for(day)
            pending = self._pending(delivery)
            if not pending:
                return _send_result(True, 0, True, "今日日报已发送。")

            async def mark_sent(channel: str) -> None:
                nonlocal durable
                delivery.sent.add(channel)
                try:
                    await self._store_delivery(delivery)
                    if not self._pending(delivery):
                        await self.storage.set_kv(_SENT_DATE_KEY, day)
                except Exception:
                    durable = False
                    logger.warning("Daily report delivery receipt could not be stored")

            data = await self._collect(*self._day_bounds(now))
            sent = await self.notifier.send_daily_report(day, self._render_text(day, data), pending, mark_sent)
        except Exception:
            logger.warning("Daily report delivery failed")
            return _send_result(False, 0, False, "日报发送失败。")
        remaining = len(self._pending(delivery))
        if remaining:
            message = f"本次已送达 {sent} 个通道，仍有 {remaining} 个待重试。"
        else:
            message = f"日报已发送至 {sent} 个 Webhook。"
        if not durable:
            message += "发送记录暂未保存。"
        return _send_result(remaining == 0, sent, False, message)

    async def send_if_due(self) -> bool:
        now = self._now()
        if (not self.config.enabled or not self.notifier.report_channels
                or now.time() < self.config.send_time or self._lock.locked()):
            return False
        async with self._lock:
            delivery = await self._delivery_for(now.date().isoformat())
            if not self._pending(delivery) or delivery.attempts >= 3 or now.timestamp() < delivery.next_try:
                return False
            delivery.attempts += 1
            delivery.next_try = now.timestamp() + (300 if delivery.attempts == 1 else 900)
            await self._store_delivery(delivery)
            await self._wait_delivery(now)
            return True

    async def run_schedule(self) -> None:
        while True:
            try:
                await self.send_if_due()
            except Exception:
                logger.warning("Daily report schedule check failed")
            await asyncio.sleep(20)

    @staticmethod
    def _day_bounds(now: datetime) -> tuple[int, int]:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(midnight.timestamp()), int(now.timestamp()) + 1

    async def _collect(self, start: int, end: int) -> _ReportData:
        snapshots = {
            snap.module_id: snap for snap in self.scheduler.get_snapshots()
            if snap.module_id in self._module_labels
        }
        stats = self.scheduler.compute_global_stats()
        alerts, server_alerts = await self.storage.count_daily_alerts(self.module_ids, start, end)
        return _ReportData(
            stats=stats,
            snapshots=snapshots,
            today_metrics=self._today_metrics(snapshots, start, end),
            sample_deltas=await self._sample_deltas(snapshots, start, end),
            today_alert_count=alerts,
            server_alert_count=server_alerts,
            website_ok=stats.website_ok + stats.server_sites_ok,
            website_total=stats.website_total + stats.server_sites_total,
            finance_rows=await self._finance_rows(snapshots, end - 1),
        )

    async def _finance_rows(
        self, snapshots: dict[str, ModuleSnapshot], report_time: int,
    ) -> list[_FinanceRow]:
        today = datetime.fromtimestamp(report_time, _BEIJING).date()
        rows = []
        for module_id, platform in self._finance_platforms.items():
            snapshot = snapshots.get(module_id)
            metrics = {m.key: m for m in snapshot.detail.metrics} if snapshot else {}

            def reading(key: str, period: str = "") -> tuple[str, float | None]:
                metric = metrics.get(key)
                if metric is None or snapshot is None or snapshot.updated_at > report_time:
                    return "—", None
                period_metric = metrics.get(f"{key}_period")
                if period and (period_metric is None or period_metric.value != period):
                    return "—", None
                number = _number(metric.numeric_value)
                if (snapshot.status in (ModuleStatus.OK, ModuleStatus.WARN)
                        and metric.status == ModuleStatus.OK and number is not None):
                    return _amount(number), number
                if number is not None or re.fullmatch(r"-?\d{1,13}\.\d{2}", str(metric.value), re.ASCII):
                    amount = _amount(number) if number is not None else metric.value
                    return f"{amount}（上次有效）", None
                return "—", None

            balance, _ = reading("finance_gateway_balance")
            daily, daily_value = reading("finance_recharge_today", today.isoformat())
            monthly, _ = reading("finance_recharge_month", today.strftime("%Y-%m"))
            today_sample = yesterday_sample = yesterday_amount = "—"
            difference = "暂无同期数据"
            if daily_value is not None and snapshot:
                sample = datetime.fromtimestamp(snapshot.updated_at, _BEIJING)
                today_sample = sample.strftime("%m-%d %H:%M:%S")
                target = sample - timedelta(days=1)
                earliest = max(target.replace(hour=0, minute=0, second=0),
                               target - timedelta(minutes=self.config.comparison_tolerance_minutes))
                samples = await self.storage.daily_metric_samples(
                    module_id, "finance_recharge_today", int(earliest.timestamp()), int(target.timestamp()) + 1,
                )
                for ts, value in reversed(samples):
                    if _number(value) is not None:
                        yesterday_sample = datetime.fromtimestamp(ts, _BEIJING).strftime("%m-%d %H:%M:%S")
                        yesterday_amount = _amount(value)
                        delta = Decimal(daily) - Decimal(yesterday_amount)
                        difference = f"{delta:+.2f}" if delta else "0.00"
                        break
            rows.append(_FinanceRow(platform, balance, daily, monthly, yesterday_amount,
                                    difference, today_sample, yesterday_sample))
        return rows

    def _render_text(self, day: str, data: _ReportData) -> str:
        stats = data.stats
        server_warn = sum(
            snap.category == ModuleCategory.SERVER
            and snap.status == ModuleStatus.WARN
            and any(m.key in _SERVER_WARNING_KEYS and m.status == ModuleStatus.WARN for m in snap.detail.metrics)
            for snap in data.snapshots.values()
        )
        lines = [
            f"业务监控日报 {day}",
            f"代理采集成功 {stats.agency_collected_ok}/{stats.agency_configured_total}，业务正常 {stats.agency_ok}/{stats.agency_configured_total}",
            f"服务器 {_amount(stats.server_online, decimals=0)}/{_amount(stats.server_total, decimals=0)} 在线，资源或拨测预警 {server_warn} 个",
            f"网站 {data.website_ok}/{data.website_total} 正常",
            f"今日告警 {data.today_alert_count} 条，服务器今日告警 {data.server_alert_count} 条，凭据失效 {_amount(stats.auth_expired_count, decimals=0)} 个",
            "",
            f"可提现人民币总计 {_amount(stats.cny_withdrawable_total if stats.cny_withdrawable_source_count else None, '元')}，金币/平台币余额 {_amount(stats.coin_balance_total)}",
            f"本月新增用户 {_amount(stats.month_new_users_total, '人', decimals=0)}，待处理 {_amount(stats.pending_todo_count, '项', decimals=0)}",
            f"即将到期 {_amount(stats.expiring_soon_total, '项', decimals=0)}，急需回访 {_amount(stats.need_visit_total, '人', decimals=0)}",
            "",
            "模块状态",
        ]
        for module_id, label in self._module_labels.items():
            snapshot = data.snapshots.get(module_id)
            state = _STATUS_LABELS.get(snapshot.status, "待采集") if snapshot else "待采集"
            lines.append(f"{label} {state}")

        if data.finance_rows:
            lines.extend(["", "自营平台（北京时间）"])
            for row in data.finance_rows:
                lines.append(f"{row.platform} 网关余额 {row.gateway_balance}，今日充值 {row.today_recharge}，本月充值 {row.month_recharge}")
                lines.append(f"今日采样 {row.today_sample}，昨日同期 {row.yesterday_recharge}（{row.yesterday_sample}），差额 {row.difference}")

        today_by_platform: dict[str, list[str]] = {}
        for item in data.today_metrics:
            today_by_platform.setdefault(item.platform, []).append(f"{item.metric} {item.value}")
        if today_by_platform:
            lines.extend(["", "今日业务"])
            lines.extend(f"{platform} {'，'.join(metrics)}" for platform, metrics in today_by_platform.items())
        if data.sample_deltas:
            lines.extend(["", "当日样本区间增量"])
            lines.extend(f"{item.platform} {item.metric} {item.value}{item.sample_note}" for item in data.sample_deltas)
        return "\n".join(lines)

    async def _structured_report(self, data: _ReportData, start: int, end: int) -> dict[str, Any]:
        stats = data.stats
        events = await self.storage.recent_daily_alerts(self.module_ids, start, end)
        return {
            "generated_at": end - 1,
            "cny_withdrawable_total": (stats.cny_withdrawable_total if stats.cny_withdrawable_source_count else None),
            "coin_balance_total": stats.coin_balance_total,
            "month_new_users_total": stats.month_new_users_total,
            "pending_todo_count": stats.pending_todo_count,
            "expiring_soon_total": stats.expiring_soon_total,
            "need_visit_total": stats.need_visit_total,
            "auth_expired_count": stats.auth_expired_count,
            "server_online": stats.server_online,
            "server_total": stats.server_total,
            "agency_ok": stats.agency_ok,
            "agency_collected_ok": stats.agency_collected_ok,
            "agency_configured_total": stats.agency_configured_total,
            "website_ok": data.website_ok,
            "website_total": data.website_total,
            "finance_rows": [asdict(row) for row in data.finance_rows],
            "today_alert_count": data.today_alert_count,
            "server_alert_count": data.server_alert_count,
            "business_rows": [
                {"platform": item.platform, "metric": item.metric, "value": item.value}
                for item in (*data.today_metrics, *data.sample_deltas)
            ],
            "incidents": [
                {
                    "created_at": created_at,
                    "platform": self._module_labels[module_id],
                    "message": _ALERT_LABELS.get(fingerprint, "模块预警" if level == "warn" else "模块异常"),
                }
                for module_id, level, fingerprint, created_at in events
            ],
        }

    def _report_fields(self, snapshots: dict[str, ModuleSnapshot], *, delta: bool):
        for module_id in self.module_ids:
            if module_id not in self._module_labels:
                continue
            state = self.scheduler.get_state(module_id)
            snapshot = snapshots.get(module_id)
            roles = dict(getattr(state.plugin, "report_roles", {}) if state else {})
            if snapshot is not None:
                roles.update({m.key: m.report_role for m in snapshot.detail.metrics if m.report_role})
            for key, role in roles.items():
                if role in _REPORT_FIELDS and role.endswith("_delta") == delta:
                    yield module_id, key, _REPORT_FIELDS[role]

    def _today_metrics(self, snapshots: dict[str, ModuleSnapshot], start: int, end: int) -> list[_BusinessMetric]:
        rows = []
        for module_id, key, (label, unit, decimals) in self._report_fields(snapshots, delta=False):
            snapshot = snapshots.get(module_id)
            if (snapshot is None or snapshot.status not in (ModuleStatus.OK, ModuleStatus.WARN)
                    or not start <= snapshot.updated_at < end):
                continue
            metric = next((m for m in snapshot.detail.metrics if m.key == key), None)
            if metric and metric.status in (ModuleStatus.OK, ModuleStatus.WARN) and _number(metric.numeric_value) is not None:
                rows.append(_BusinessMetric(
                    self._module_labels[module_id], label, _amount(metric.numeric_value, unit, decimals=decimals),
                ))
        return rows

    async def _sample_deltas(self, snapshots: dict[str, ModuleSnapshot], start: int, end: int) -> list[_BusinessMetric]:
        rows = []
        for module_id, key, (label, unit, decimals) in self._report_fields(snapshots, delta=True):
            samples = await self.storage.daily_metric_samples(module_id, key, start, end)
            if len(samples) < 2 or samples[0][0] >= samples[-1][0]:
                continue
            first_time, first_value = samples[0]
            last_time, last_value = samples[-1]
            values = [_number(value) for _, value in samples]
            if any(value is None for value in values) or any(
                current < previous for previous, current in zip(values, values[1:])
                if previous is not None and current is not None
            ):
                continue
            amount = _number(last_value - first_value)
            if amount is None:
                continue
            first = datetime.fromtimestamp(first_time).strftime("%H:%M")
            last = datetime.fromtimestamp(last_time).strftime("%H:%M")
            rows.append(_BusinessMetric(
                self._module_labels[module_id], f"{label}增加", _amount(amount, unit, decimals=decimals),
                f"（{first}–{last}，{len(samples)} 个样本）",
            ))
        return rows
