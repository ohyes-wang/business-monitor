from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import cast

from backend.core.plugin_base import BaseMonitorPlugin

from .catalog import OverviewPriceRole, PriceCapture, normalize_catalog_capture
from .errors import PricePromotionUnavailable


@dataclass(frozen=True)
class PriceProvider:
    label: str
    roles: tuple[OverviewPriceRole, ...]
    normalize: Callable[[str, dict], PriceCapture]
    legacy_path: str | None = None
    legacy_site_prefix: bool = True
    baseline_file: str | None = None
    secondary_baseline_file: str | None = None
    promotion_name: str | None = None
    adopted_plan_ids: bool = False

    def supports(self, plugin: BaseMonitorPlugin) -> bool:
        return bool(plugin.config.get("enabled", True) and callable(getattr(plugin, "collect_price_catalog", None)))

    async def collect(self, plugin: BaseMonitorPlugin) -> dict:
        collect = cast(Callable[[], Awaitable[dict]], getattr(plugin, "collect_price_catalog"))
        return await collect()

    def roles_for_group(self, _group_id: str) -> list[OverviewPriceRole]:
        return list(self.roles)

    def promotion_unavailable(self, _exc: PricePromotionUnavailable) -> str:
        return f"无法读取{self.label}的推广价格。"


PRICE_PROVIDERS: dict[str, PriceProvider] = {
    "demo_pricing": PriceProvider(
        label="演示数据 · 代理平台",
        roles=(
            OverviewPriceRole(key="cost", label="演示成本", unit="元"),
            OverviewPriceRole(key="original", label="演示原价", unit="元"),
        ),
        normalize=partial(normalize_catalog_capture, roles=("cost", "original")),
    ),
}
