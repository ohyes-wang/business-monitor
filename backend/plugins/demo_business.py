from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.schema import MetricItem, ModuleDetail, ModuleSnapshot, ModuleStatus, ModuleSummary
from backend.plugins.mock_plugin import MockMonitorPlugin


class DemoPricingPlugin(MockMonitorPlugin):
    """Offline agency demo with two deterministic price captures."""

    plugin_type = "demo_pricing"

    def __init__(self, module_id, name, config, secret_store):
        super().__init__(module_id, name, config, secret_store)
        self._alternate_price = False

    async def collect_price_catalog(self) -> dict:
        cost = "24.00" if self._alternate_price else "20.00"
        self._alternate_price = not self._alternate_price
        return {
            "collected_at": int(time.time()),
            "products": [{
                "id": "demo-plan",
                "label": "演示套餐",
                "plans": [{
                    "id": "basic",
                    "name": "基础版",
                    "prices": [{"period": "30 天", "cost": cost, "original": "30.00"}],
                }],
            }],
        }


class DemoFinancePlugin(BaseMonitorPlugin):
    """Synthetic business metrics for the dashboard and daily report."""

    plugin_type = "demo_finance"

    async def poll(self) -> dict:
        now = datetime.now(timezone(timedelta(hours=8)))
        phase = (int(now.timestamp()) // 10) % 8
        readings = (
            ("finance_gateway_balance", "网关余额", 480 + phase * 2),
            ("finance_recharge_today", "今日充值", 80 + now.hour * 4),
            ("finance_recharge_month", "本月充值", 100 * now.day + now.hour * 4),
        )
        metrics = [
            MetricItem(key=key, label=label, value=f"{amount:.2f}", numeric_value=amount, unit="CNY")
            for key, label, amount in readings
        ]
        metrics.extend([
            MetricItem(key="finance_recharge_today_period", label="日统计周期", value=now.date().isoformat()),
            MetricItem(key="finance_recharge_month_period", label="月统计周期", value=now.strftime("%Y-%m")),
        ])
        return ModuleSnapshot(
            module_id=self.module_id,
            name=self.name,
            category="custom",
            status=ModuleStatus.OK,
            updated_at=int(now.timestamp()),
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(badge_label="数据来源", badge_value="演示数据"),
            detail=ModuleDetail(metrics=metrics, chart_series_keys=[key for key, _, _ in readings]),
        ).model_dump(mode="json")
