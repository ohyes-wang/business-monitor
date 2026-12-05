from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterator
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, NotRequired, TypedDict


PriceRole = Literal["cost", "original", "quote"]
ChangeKind = Literal[
    "price_changed", "price_missing", "price_available",
    "plan_added", "plan_missing", "plan_changed", "period_added", "period_missing",
]

_AMOUNT = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_PROTOCOL = re.compile(r"(?<![A-Za-z0-9])(SK5|L2TP)(?![A-Za-z0-9])", re.IGNORECASE)

PriceCategory = Literal["SK5", "L2TP", "other"]
PriceGroupStatus = Literal["current", "previous_valid", "unavailable"]
_PRICE_EVENT_KINDS = {"price_changed", "price_available", "price_missing"}


class PricePeriod(TypedDict):
    label: str
    prices: dict[PriceRole, str | None]


class PricePlan(TypedDict):
    id: str | None
    name: str
    series: str | None
    periods: dict[str, PricePeriod]


class PriceGroup(TypedDict):
    label: str
    plans: dict[str, PricePlan]
    collected_at: NotRequired[int]
    rate: NotRequired[str]


class PriceChange(TypedDict):
    kind: ChangeKind
    product_id: str
    product_label: str
    plan_id: str | None
    plan_name: str
    period: str | None
    price_role: PriceRole | None
    before: str | None
    after: str | None
    requires_review: bool


class TimedPriceChange(PriceChange):
    collected_at: int


class PriceOverviewIndex(TypedDict):
    last_change: TimedPriceChange | None
    groups: dict[str, TimedPriceChange]
    prices: dict[str, TimedPriceChange]


class OverviewPrice(TypedDict):
    value: str | None
    last_change: TimedPriceChange | None


class OverviewPeriod(TypedDict):
    key: str
    label: str
    prices: dict[PriceRole, OverviewPrice]


class OverviewPlan(TypedDict):
    id: str | None
    key: str
    name: str
    series: str | None
    category: PriceCategory
    comparison_key: str | None
    periods: list[OverviewPeriod]


class OverviewPriceRole(TypedDict):
    key: PriceRole
    label: str
    unit: str | None


class OverviewGroup(TypedDict):
    id: str
    label: str
    category: PriceCategory
    status: PriceGroupStatus
    collected_at: int | None
    last_change: TimedPriceChange | None
    roles: list[OverviewPriceRole]
    plans: list[OverviewPlan]
    rate: NotRequired[str | None]


class PriceOverview(TypedDict):
    collected_at: int | None
    last_change: TimedPriceChange | None
    groups: list[OverviewGroup]


@dataclass(frozen=True)
class PriceCapture:
    source: str
    collected_at: int
    groups: dict[str, PriceGroup]
    unavailable_group_ids: list[str]
    independent_groups: frozenset[str] = frozenset()


def _key(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


def _plan_key(plan_id: str | None, name: str) -> str:
    return f"id:{plan_id}" if plan_id is not None else f"name:{_key(name)}"


def _label(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("报价记录的名称或周期无效")
    value = value.strip()
    if not value or len(value) > 256 or not value.isprintable():
        raise ValueError("报价记录的名称或周期无效")
    return value


def _rows(value: object) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError("报价记录的列表结构无效")
    return value


def _amount(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64 or not _AMOUNT.fullmatch(value):
        raise ValueError("报价记录的金额无效")
    return value


def _optional_rate(value: object) -> str | None:
    try:
        return _amount(value)
    except ValueError:
        return None


def _add_period(plan: PricePlan, label: str, row: dict, roles: tuple[PriceRole, ...]) -> None:
    key = _key(label)
    if key in plan["periods"]:
        raise ValueError("报价记录有重复的套餐周期")
    if "cost" not in row:
        raise ValueError("报价记录缺少成本字段")
    plan["periods"][key] = {"label": label, "prices": {role: _amount(row.get(role)) for role in roles}}


def _catalog_groups(products: object, roles: tuple[PriceRole, ...]) -> dict[str, PriceGroup]:
    groups: dict[str, PriceGroup] = {}
    for product in _rows(products):
        group_id = _label(product.get("id"))
        if group_id in groups:
            raise ValueError("报价记录有重复的分类")
        plans: dict[str, PricePlan] = {}
        for row in _rows(product.get("plans")):
            plan_id = _label(row["id"]) if row.get("id") is not None else None
            name = _label(row.get("name"))
            series = _label(row["series"]) if row.get("series") is not None else None
            plan_key = _plan_key(plan_id, name)
            if plan_key in plans:
                raise ValueError("报价记录有重复的套餐")
            plan = PricePlan(id=plan_id, name=name, series=series, periods={})
            for price in _rows(row.get("prices")):
                _add_period(plan, _label(price.get("period")), price, roles)
            plans[plan_key] = plan
        groups[group_id] = {"label": _label(product.get("label")), "plans": plans}
    return groups


def _capture_time(payload: dict) -> int:
    collected_at = payload.get("collected_at")
    if type(collected_at) is not int or collected_at <= 0:
        raise ValueError("报价记录的采集时间无效")
    return collected_at


def normalize_catalog_capture(
    source: str, payload: dict, *, roles: tuple[PriceRole, ...], promotion_name: str | None = None,
) -> PriceCapture:
    if promotion_name is not None and payload.get("promotion_name") != promotion_name:
        raise ValueError("报价记录的推广来源无效")
    return PriceCapture(source, _capture_time(payload), _catalog_groups(payload.get("products"), roles), [])


def _change(
    kind: ChangeKind,
    product_id: str,
    product_label: str,
    plan: PricePlan,
    *,
    period: str | None = None,
    price_role: PriceRole | None = None,
    before: str | None = None,
    after: str | None = None,
    requires_review: bool = False,
) -> PriceChange:
    return PriceChange(
        kind=kind, product_id=product_id, product_label=product_label,
        plan_id=plan["id"], plan_name=plan["name"], period=period, price_role=price_role,
        before=before, after=after, requires_review=requires_review,
    )


def _specification(plan: PricePlan) -> str:
    return " · ".join(part for part in (plan["name"], plan["series"]) if part)


def legacy_plan_keys(old: PriceGroup, identified: PriceGroup) -> dict[str, str]:
    """Pair an older unnumbered plan only when its name and periods identify a single SKU in both groups."""
    def signatures(group: PriceGroup) -> dict[tuple[str, frozenset[str]], list[str]]:
        by_spec = defaultdict(list)
        for key, plan in group["plans"].items():
            by_spec[_key(plan["name"]), frozenset(plan["periods"])].append(key)
        return by_spec

    if not any(plan["id"] is None for plan in old["plans"].values()) or not any(
        plan["id"] is not None for plan in identified["plans"].values()
    ):
        return {}
    candidates = signatures(identified)
    matches = {}
    for spec, old_keys in signatures(old).items():
        new_keys = candidates.get(spec, [])
        if len(old_keys) == len(new_keys) == 1:
            old_key, new_key = old_keys[0], new_keys[0]
            if (old["plans"][old_key]["id"] is None and identified["plans"][new_key]["id"] is not None
                    and new_key not in old["plans"]):
                matches[old_key] = new_key
    return matches


def align_legacy_group(old: PriceGroup, identified: PriceGroup) -> PriceGroup:
    matches = legacy_plan_keys(old, identified)
    if not matches:
        return old
    return {**old, "plans": {matches.get(key, key): plan for key, plan in old["plans"].items()}}


def _price_changes(
    product_id: str, product_label: str, old_plan: PricePlan, plan: PricePlan,
) -> list[PriceChange]:
    changes = []
    old_spec = (_key(old_plan["name"]), _key(old_plan["series"] or ""))
    specification = (_key(plan["name"]), _key(plan["series"] or ""))
    if old_spec != specification:
        changes.append(_change(
            "plan_changed", product_id, product_label, plan,
            before=_specification(old_plan), after=_specification(plan),
        ))
    old_periods, periods = old_plan["periods"], plan["periods"]
    for key in dict.fromkeys((*old_periods, *periods)):
        old, current = old_periods.get(key), periods.get(key)
        if old is None:
            assert current is not None
            changes.append(_change("period_added", product_id, product_label, plan, period=current["label"], after=current["label"]))
            continue
        if current is None:
            changes.append(_change("period_missing", product_id, product_label, plan, period=old["label"], before=old["label"]))
            continue
        for role in dict.fromkeys((*old["prices"], *current["prices"])):
            before, after = old["prices"].get(role), current["prices"].get(role)
            if before == after or (before is not None and after is not None and Decimal(before) == Decimal(after)):
                continue
            kind: ChangeKind
            if before is None:
                kind = "price_available"
            elif after is None:
                kind = "price_missing"
            else:
                kind = "price_changed"
            changes.append(_change(
                kind, product_id, product_label, plan, period=current["label"],
                price_role=role, before=before, after=after,
            ))
    return changes


def _group_changes(product_id: str, old: PriceGroup | None, current: PriceGroup | None) -> list[PriceChange]:
    if current is not None:
        label = current["label"]
    else:
        assert old is not None
        label = old["label"]
    if old is not None and current is not None:
        old = align_legacy_group(old, current)
    old_plans = old["plans"] if old is not None else {}
    plans = current["plans"] if current is not None else {}
    removed = old_plans.keys() - plans.keys()
    added = plans.keys() - old_plans.keys()
    removed_without_id = any(old_plans[key]["id"] is None for key in removed)
    added_without_id = any(plans[key]["id"] is None for key in added)
    changes = []
    for key in dict.fromkeys((*old_plans, *plans)):
        old_plan, plan = old_plans.get(key), plans.get(key)
        if old_plan is None:
            assert plan is not None
            changes.append(_change(
                "plan_added", product_id, label, plan, after=_specification(plan),
                requires_review=removed_without_id or (bool(removed) and plan["id"] is None),
            ))
        elif plan is None:
            changes.append(_change(
                "plan_missing", product_id, label, old_plan, before=_specification(old_plan),
                requires_review=added_without_id or (bool(added) and old_plan["id"] is None),
            ))
        else:
            changes.extend(_price_changes(product_id, label, old_plan, plan))
    return changes


def compare_price_capture(
    previous_groups: dict[str, PriceGroup] | None, capture: PriceCapture,
) -> tuple[list[PriceChange], dict[str, PriceGroup]]:
    """比较两次已取得的报价，分项失败时保留该分项最近的有效数据。"""
    groups = dict(capture.groups)
    if previous_groups is None:
        return [], groups
    for product_id in capture.unavailable_group_ids:
        if product_id in previous_groups:
            groups[product_id] = previous_groups[product_id]

    changes = []
    for product_id in dict.fromkeys((*previous_groups, *capture.groups)):
        if product_id in capture.unavailable_group_ids:
            continue
        previous = previous_groups.get(product_id)
        # 独立采集分项首次取得有效结果时，只建立自己的比较起点。
        if product_id in capture.independent_groups and previous is None:
            continue
        changes.extend(_group_changes(product_id, previous, capture.groups.get(product_id)))
    return changes, groups


def _price_key(product: str, plan: str, period: str, role: PriceRole) -> str:
    return json.dumps([product, plan, period, role], ensure_ascii=False, separators=(",", ":"))


def _cells(groups: dict[str, PriceGroup]) -> Iterator[tuple[str, str, str, PriceRole]]:
    for product, group in groups.items():
        for plan, plan_data in group["plans"].items():
            for period, price in plan_data["periods"].items():
                for role in price["prices"]:
                    yield product, plan, period, role


def empty_price_overview_index() -> PriceOverviewIndex:
    return {"last_change": None, "groups": {}, "prices": {}}


def update_price_overview_index(
    previous: PriceOverviewIndex, groups: dict[str, PriceGroup], changes: list[PriceChange], collected_at: int,
    previous_groups: dict[str, PriceGroup] | None = None,
) -> PriceOverviewIndex:
    index = empty_price_overview_index()
    index["last_change"] = previous["last_change"]
    index["groups"] = {key: item for key, item in previous["groups"].items() if key in groups}
    old_keys = {
        (product, new): old for product, group in (previous_groups or {}).items() if product in groups
        for old, new in legacy_plan_keys(group, groups[product]).items()
    }
    for cell in _cells(groups):
        key = _price_key(*cell)
        product, plan, period, role = cell
        old_key = _price_key(product, old_keys.get((product, plan), plan), period, role)
        if old_key in previous["prices"]:
            index["prices"][key] = previous["prices"][old_key]
    latest: dict[str, TimedPriceChange] = {}
    for change in changes:
        product = change["product_id"]
        group = groups.get(product)
        timestamp = group.get("collected_at", collected_at) if group is not None else collected_at
        event = TimedPriceChange(**change, collected_at=timestamp)
        latest.setdefault(product, event)
        period, role = change["period"], change["price_role"]
        if change["kind"] in _PRICE_EVENT_KINDS and period is not None and role is not None:
            key = _price_key(product, _plan_key(change["plan_id"], change["plan_name"]), _key(period), role)
            index["prices"][key] = event
    if latest:
        index["last_change"] = max(latest.values(), key=lambda change: change["collected_at"])
        index["groups"].update({key: event for key, event in latest.items() if key in groups})
    return index


class PriceOverviewHistory:
    """兼容未建立总览索引的记录，自最新的有变化记录向前查找。"""

    def __init__(self, groups: dict[str, PriceGroup]):
        self.index = empty_price_overview_index()
        self._pending_groups = set(groups)
        self._pending_prices = set(_cells(groups))

    def add_record(self, changes: list[PriceChange], collected_at: int,
                   aliases: dict[str, dict[str, str]] | None = None) -> bool:
        for change in changes:
            product = change["product_id"]
            event = TimedPriceChange(**change, collected_at=collected_at)
            if self.index["last_change"] is None:
                self.index["last_change"] = event
            if product in self._pending_groups:
                self.index["groups"][product] = event
                self._pending_groups.remove(product)

            plan = _plan_key(change["plan_id"], change["plan_name"])
            if aliases:
                plan = aliases.get(product, {}).get(plan, plan)
            period = _key(change["period"] or "")
            role = change["price_role"]
            if change["kind"] in _PRICE_EVENT_KINDS and role is not None:
                cell = (product, plan, period, role)
                if cell in self._pending_prices:
                    self.index["prices"][_price_key(*cell)] = event
                    self._pending_prices.remove(cell)
            elif change["kind"] in ("plan_added", "plan_missing"):
                self._pending_prices = {cell for cell in self._pending_prices if cell[:2] != (product, plan)}
            elif change["kind"] in ("period_added", "period_missing"):
                self._pending_prices = {cell for cell in self._pending_prices if cell[:3] != (product, plan, period)}
        return self.index["last_change"] is not None and not (self._pending_groups or self._pending_prices)


def _category(group_id: str, name: str = "") -> PriceCategory:
    explicit = group_id.upper()
    if explicit == "SK5" or explicit == "L2TP":
        return explicit
    indicated = {value.upper() for value in _PROTOCOL.findall(_key(name))}
    if indicated == {"SK5"}:
        return "SK5"
    if indicated == {"L2TP"}:
        return "L2TP"
    return "other"


def build_price_overview(
    roles_for_group: Callable[[str], list[OverviewPriceRole]], catalog: dict[str, PriceGroup],
    unavailable: list[str], index: PriceOverviewIndex,
    collected_at: int | None, older_group_times: dict[str, int], *, include_rate: bool = False,
) -> PriceOverview:
    groups: list[OverviewGroup] = []
    for product in dict.fromkeys((*catalog, *unavailable)):
        group = catalog.get(product)
        group_time = group.get("collected_at") if group is not None else None
        status: PriceGroupStatus = "current"
        if product in unavailable:
            status = "previous_valid" if group is not None else "unavailable"
            group_time = group_time or older_group_times.get(product)
        else:
            group_time = group_time or collected_at
        plans: list[OverviewPlan] = []
        for plan_key, plan in (group["plans"].items() if group is not None else ()):
            periods = [OverviewPeriod(
                key=period_key, label=period["label"], prices={
                    role: OverviewPrice(
                        value=amount, last_change=index["prices"].get(_price_key(product, plan_key, period_key, role)),
                    )
                    for role, amount in period["prices"].items()
                },
            ) for period_key, period in plan["periods"].items()]
            plans.append(OverviewPlan(
                id=plan["id"], key=plan_key, name=plan["name"], series=plan["series"],
                category=_category(product, plan["name"]), comparison_key=None, periods=periods,
            ))
        result = OverviewGroup(
            id=product, label=group["label"] if group is not None else product.upper(), category=_category(product),
            status=status, collected_at=group_time, last_change=index["groups"].get(product),
            roles=roles_for_group(product), plans=plans,
        )
        if include_rate:
            result["rate"] = _optional_rate(group.get("rate") if group is not None else None)
        groups.append(result)
    return {"collected_at": collected_at, "last_change": index["last_change"], "groups": groups}
