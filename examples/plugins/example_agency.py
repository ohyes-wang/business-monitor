from __future__ import annotations

import time

from backend.plugin_api import (
    PLUGIN_API_VERSION,
    BaseMonitorPlugin,
    MetricItem,
    ModuleAction,
    ModuleCategory,
    ModuleDetail,
    ModuleSnapshot,
    ModuleStatus,
    ModuleSummary,
)


class ExampleAgencyPlugin(BaseMonitorPlugin):
    """用本地模拟数据演示插件接口。"""

    plugin_type = "example_agency"
    plugin_api_version = PLUGIN_API_VERSION
    business_metrics = {"withdrawable_cny": "demo_cash", "month_new_users": "demo_registrations"}
    trend_series = {"balance": "demo_cash", "registrations": "demo_registrations"}

    async def poll(self) -> dict:
        params = self.config.get("params", {})
        cash = float(params.get("cash", 0))
        registrations = int(params.get("registrations", 0))
        metrics = [
            MetricItem(key="demo_cash", label="可提现金额", value=f"{cash:.2f}", numeric_value=cash, unit="CNY"),
            MetricItem(key="demo_registrations", label="本月注册量", value=str(registrations),
                       numeric_value=registrations, unit="人", counter_policy="monthly"),
        ]
        return ModuleSnapshot(
            module_id=self.module_id,
            category=ModuleCategory.AGENCY,
            name=self.name,
            status=ModuleStatus.OK,
            updated_at=int(time.time()),
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(badge_label="可提现金额", badge_value=f"¥{cash:.2f}"),
            detail=ModuleDetail(metrics=metrics, chart_series_keys=[metric.key for metric in metrics]),
            actions=[ModuleAction(id="force_poll", label="立即采集")],
        ).model_dump(mode="json")
