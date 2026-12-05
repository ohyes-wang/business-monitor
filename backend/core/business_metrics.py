from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from backend.core.schema import BusinessMetricRole, MetricItem, ModuleStatus


CNY_UNITS = frozenset({"cny", "元", "人民币", "¥", "￥"})
COIN_UNITS = frozenset({"金币", "平台币"})
COUNT_UNITS = frozenset({"人", "个", "条", "户", "账户"})
LINE_EXPIRY_KEYS = (
    "sk5_expire_instance_count",
    "l2tp_expire_instance_count",
    "android_expire_instance_count",
)
VALID_STATUSES = (ModuleStatus.OK, ModuleStatus.WARN)


@dataclass(frozen=True)
class AgencyBusinessMetrics:
    cny_withdrawable: float | None
    coin_balance: float | None
    month_new_users: int | None
    expiring_soon: int
    need_visit: int
    coin_alert_balance: float | None
    unavailable_warnings: frozenset[str] = frozenset()
    unavailable_metric_keys: frozenset[str] = frozenset()


def read_agency_business_metrics(
    metrics: list[MetricItem],
    plugin_type: str,
    *,
    declarations: Mapping[BusinessMetricRole, str | list[str]] | None = None,
    warning_sources: dict[str, list[str]] | None = None,
) -> AgencyBusinessMetrics:
    valid = {
        metric.key: (float(value), (metric.unit or "").strip().casefold())
        for metric in metrics
        if metric.status in VALID_STATUSES
        and isinstance(value := metric.numeric_value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    }
    if declarations is not None:
        return _read_declared_metrics(valid, plugin_type, declarations, warning_sources)

    def balance(keys: tuple[str, ...], units: frozenset[str], warning: str = "") -> float | None:
        for key in keys:
            entry = valid.get(key)
            if entry is not None and entry[1] in units:
                if warning and warning_sources is not None:
                    warning_sources[warning] = [key]
                return entry[0]
        return None

    def count(*keys: str, warning: str = "") -> int | None:
        for key in keys:
            entry = valid.get(key)
            if entry is not None and entry[0].is_integer():
                if warning and warning_sources is not None and entry[0] > 0:
                    warning_sources.setdefault(warning, []).append(key)
                return int(entry[0])
        return None

    cny = balance(("commission_available", "balance"), CNY_UNITS)
    line_counts = [count(key, warning="expiring_soon") for key in LINE_EXPIRY_KEYS]
    if any(value is not None for value in line_counts):
        expiring_lines = sum(value or 0 for value in line_counts)
    else:
        expiring_lines = count("today_threeExpiredCount", "month_threeExpiredCount", warning="expiring_soon") or 0

    coins = balance(("coin_balance", "money", "agentGoldSurplus"), COIN_UNITS | {""}, warning="low_coin_balance")
    return AgencyBusinessMetrics(
        cny_withdrawable=cny,
        coin_balance=coins,
        coin_alert_balance=coins,
        month_new_users=count("month_recommend_user_count", "new_users_month", "month_userRegisterCount"),
        expiring_soon=expiring_lines + (count("account_expiring_7d", warning="expiring_soon") or 0),
        need_visit=count("urgent_followups", "wages_visitCount", warning="need_visit") or 0,
    )


def _read_declared_metrics(
    valid: dict[str, tuple[float, str]],
    plugin_type: str,
    declarations: Mapping[BusinessMetricRole, str | list[str]],
    warning_sources: dict[str, list[str]] | None,
) -> AgencyBusinessMetrics:
    unavailable: set[str] = set()
    unavailable_keys: set[str] = set()

    def amount(key: str | list[str] | None, units: frozenset[str], warning: str = "") -> float | None:
        if isinstance(key, list) and len(key) == 1:
            key = key[0]
        if not isinstance(key, str):
            return None
        entry = valid.get(key)
        if entry is not None and entry[1] in units:
            if warning and warning_sources is not None:
                warning_sources[warning] = [key]
            return entry[0]
        if warning:
            unavailable.add(warning)
        unavailable_keys.add(key)
        return None

    def count(role: BusinessMetricRole, warning: str = "") -> int | None:
        selection = declarations.get(role)
        keys = [selection] if isinstance(selection, str) else selection
        if not keys:
            return None
        values: dict[str, int] = {}
        for key in keys:
            entry = valid.get(key)
            if entry is None or entry[1] not in COUNT_UNITS or not entry[0].is_integer():
                unavailable_keys.add(key)
            else:
                values[key] = int(entry[0])
        if len(values) != len(keys):
            if warning:
                unavailable.add(warning)
            return None
        if warning and warning_sources is not None:
            warning_sources[warning] = [key for key, value in values.items() if value]
        return sum(values.values())

    cash_key = declarations.get("withdrawable_cny")
    if isinstance(cash_key, list) and len(cash_key) == 1:
        cash_key = cash_key[0]
    coin_key = declarations.get("coin_balance")
    alert_coin_key = declarations.get("coin_alert_balance", coin_key)
    return AgencyBusinessMetrics(
        cny_withdrawable=amount(cash_key, CNY_UNITS),
        coin_balance=amount(coin_key, COIN_UNITS),
        coin_alert_balance=amount(alert_coin_key, COIN_UNITS, "low_coin_balance"),
        month_new_users=count("month_new_users"),
        expiring_soon=count("expiring_soon", "expiring_soon") or 0,
        need_visit=count("need_visit", "need_visit") or 0,
        unavailable_warnings=frozenset(unavailable),
        unavailable_metric_keys=frozenset(unavailable_keys),
    )


def business_warnings(metrics: AgencyBusinessMetrics, params: dict[str, Any]) -> list[tuple[str, str]]:
    def threshold(key: str, default: float = 0) -> float:
        value = params.get(key, default)
        if not isinstance(value, (int, float, str)) or isinstance(value, bool):
            return 0
        try:
            result = float(value)
        except (ValueError, OverflowError):
            return 0
        return result if math.isfinite(result) and result > 0 else 0

    warnings: list[tuple[str, str]] = []
    expire = threshold("expire_warn_threshold", 1)
    visit = threshold("visit_warn_threshold", 1)
    coin = threshold("coin_warn_threshold")
    if expire and metrics.expiring_soon >= expire:
        warnings.append(("expiring_soon", f"7 天内到期线路或账户 {metrics.expiring_soon} 个（阈值 {expire:g}）"))
    if visit and metrics.need_visit >= visit:
        warnings.append(("need_visit", f"急需回访用户 {metrics.need_visit} 人（阈值 {visit:g}）"))
    if coin and metrics.coin_alert_balance is not None and metrics.coin_alert_balance < coin:
        warnings.append(("low_coin_balance", f"金币/平台币余额 {metrics.coin_alert_balance:.2f} 低于阈值 {coin:g}"))
    return warnings
