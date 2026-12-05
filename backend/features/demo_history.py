from __future__ import annotations

import math

from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.schema import MetricItem


def has_demo_history(plugin: BaseMonitorPlugin) -> bool:
    return plugin.plugin_type in {"mock", "demo_pricing", "demo_finance"} and (
        (plugin.config.get("params") or {}).get("demo_history") is True
    )


def add_demo_history(points: list[dict], metric: MetricItem, now: int) -> list[dict]:
    """Fill the initial 24-hour view of a demo with local samples before its recorded data."""
    if metric.numeric_value is None:
        return points
    start = now - 24 * 3600
    first = points[0]["recorded_at"] if points else now + 1
    baseline = metric.numeric_value
    preview = []
    for at in range(start + 60, min(now + 1, first), 600):
        sample = baseline
        if metric.key != "http_status":
            factor = 0.88 + 0.12 * math.sin(at / 5400) + 0.05 * math.sin(at / 1400)
            sample = max(0.0, baseline * factor)
            if metric.unit == "%":
                sample = min(100.0, sample)
            if metric.unit in {"项", "单", "人", "件", "天"}:
                sample = round(sample)
        preview.append({"recorded_at": at, "numeric_value": round(sample, 2), "status": "ok"})
    return preview + points
