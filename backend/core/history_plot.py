"""按实际时间轴压缩绘图数据；精确计算始终在抽样前完成。"""
from __future__ import annotations

from datetime import datetime, timedelta
from itertools import chain, groupby
from math import isfinite

Point = tuple[int, float | None, str]


def aligned_points(rows, keys: list[str]) -> list[Point]:
    def value(amount, status):
        return amount if status in ("ok", "warn") and amount is not None and isfinite(amount) else None

    if len(keys) == 1:
        return [(ts, value(amount, status), status) for ts, amount, status, _ in rows]
    points = []
    for ts, group in groupby(rows, key=lambda row: row[0]):
        # 同一秒重复写入时与前端历史合并规则一致，使用该指标的最后一条记录。
        parts = {key: value(amount, status) for _, amount, status, key in group}
        total = sum(parts.values()) if len(parts) == len(keys) and None not in parts.values() else None
        if total is not None and not isfinite(total):
            total = None
        points.append((ts, total, "ok" if total is not None else "stale"))
    return points


def daily_net(points: list[Point], policy: str) -> list[Point]:
    samples = (point for point in points if point[1] is not None)
    previous_day = previous = None
    result = []
    for day, group in groupby(samples, key=lambda point: datetime.fromtimestamp(point[0]).date()):
        first = next(group)
        consecutive = previous_day is not None and previous_day + timedelta(days=1) == day
        baseline = previous if consecutive and (policy == "cumulative" or previous_day.month == day.month) else first
        prior = baseline[1]
        reset = False
        last = first
        for last in chain((first,), group):
            amount = last[1]
            reset |= (prior > 0 and amount == 0) if policy == "monthly-net" else amount < prior
            prior = amount
        difference = last[1] - baseline[1]
        valid = last[0] > baseline[0] and not reset and isfinite(difference)
        result.append((last[0], round(difference, 6) if valid else None, last[2] if valid else "stale"))
        previous_day, previous = day, last
    return result


def plot_history(rows, keys: list[str], limit: int, policy: str | None, max_gap: int | None) -> dict:
    samples = aligned_points(rows, keys)
    sample_count = len(samples)
    points = daily_net(samples, policy) if policy else samples
    if not points:
        return {"points": [], "sample_count": sample_count}
    last = len(points) - 1
    essential = {0, last}
    spans = [0] * len(points)
    for i in range(1, len(points)):
        ts, val, _ = points[i]
        prev_ts, prev_val, _ = points[i - 1]
        interrupted = (val is None) != (prev_val is None)
        if policy:
            previous_day = datetime.fromtimestamp(prev_ts).date()
            if datetime.fromtimestamp(ts).date() - previous_day > timedelta(days=1):
                interrupted = True
        if not policy and max_gap and ts - prev_ts > max_gap:
            interrupted = True
        if interrupted:
            essential.update((i - 1, i))
        spans[i] = spans[i - 1] + int(interrupted)
    if len(points) <= limit:
        selected = range(len(points))
    else:
        # 极端碎片化时有界返回，并为跨过任一缺口的点标注断线。
        if len(essential) > limit - 2:
            essential = {0, last}
        buckets = max(1, (limit - len(essential)) // 2)
        start = points[0][0]
        duration = max(1, points[-1][0] - start + 1)
        extrema = {}
        for i, (ts, val, _) in enumerate(points):
            if val is None:
                continue
            bucket = (ts - start) * buckets // duration
            if bucket not in extrema:
                extrema[bucket] = [i, i]
            else:
                bounds = extrema[bucket]
                if val < points[bounds[0]][1]:
                    bounds[0] = i
                if val > points[bounds[1]][1]:
                    bounds[1] = i
        for low, high in extrema.values():
            essential.update((low, high))
        selected = sorted(essential)
    output = []
    previous_span = None
    for i in selected:
        ts, val, status = points[i]
        item = {"recorded_at": ts, "numeric_value": val, "status": status}
        if previous_span is not None and previous_span != spans[i]:
            item["break_before"] = True
        previous_span = spans[i]
        output.append(item)
    return {"points": output, "sample_count": sample_count}
