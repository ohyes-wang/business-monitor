import sqlite3
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.core.config import AppConfig
from backend.core.history_plot import plot_history
from backend.main import create_app


def test_budget_preserves_extrema_endpoints_and_gap_boundaries():
    rows = [(i, float(i % 9), "ok", "a") for i in range(200)]
    rows[28] = (28, -500., "ok", "a")
    rows[45] = (45, 900., "ok", "a")
    rows[60] = (60, 1000., "stale", "a")
    del rows[87:104]
    result = plot_history(rows, ["a"], 32, None, 2)
    selected = {p["recorded_at"]: p for p in result["points"]}
    assert len(rows) == result["sample_count"] == 183
    assert len(selected) <= 32
    assert selected[0]["numeric_value"] == 0 and selected[199]["numeric_value"] == 1
    assert selected[28]["numeric_value"] == -500 and selected[45]["numeric_value"] == 900
    assert selected[60]["numeric_value"] is None
    assert selected[61]["break_before"] and selected[104]["break_before"]
    assert {59, 86}.issubset(selected)


def test_many_discontinuities_never_join_two_distinct_runs():
    rows = [(i, None if i % 2 else i, "ok", "a") for i in range(109)]
    result = plot_history(rows, ["a"], 8, None, None)
    assert len(result["points"]) <= 8
    assert all(point["break_before"] for point in result["points"][1:])


def test_sums_are_aligned_before_sampling():
    rows = []
    for i in range(100):
        rows.append((i, float(i), "ok", "a"))
        if i != 39:
            rows.append((i, 100. - i, "ok", "b"))
    rows.extend([(40, 999., "ok", "b"), (41, 555., "stale", "b")])
    rows.sort(key=lambda row: row[0])
    result = plot_history(rows, ["a", "b"], 16, None, 10)
    assert result["sample_count"] == 100
    by_time = {p["recorded_at"]: p for p in result["points"]}
    assert by_time[39]["numeric_value"] is None and by_time[41]["numeric_value"] is None
    assert by_time[40]["numeric_value"] == 1039 and by_time[40]["break_before"]
    assert by_time[42]["numeric_value"] == 100 and by_time[42]["break_before"]


@pytest.mark.parametrize(("policy", "drop", "expected"), [
    ("cumulative", 2, None), ("monthly", 2, None),
    ("monthly-net", 0, None), ("monthly-net", 2, 13.0),
])
def test_daily_net_checks_every_sample_for_counter_reset(policy, drop, expected):
    start = datetime(2026, 2, 15, 12)
    rows = []
    for day, values in enumerate(([10, 12], [12, 14, drop, 22, 25], [25, 29])):
        for minute, value in enumerate(values):
            stamp = int((start + timedelta(days=day, minutes=minute)).timestamp())
            rows.append((stamp, float(value), "ok", "counter"))
    result = plot_history(rows, ["counter"], 4, policy, None)
    assert [point["numeric_value"] for point in result["points"]] == [2, expected, 4]
    assert result["sample_count"] == 9


def test_raw_api_stays_exact_and_plot_api_is_opt_in(tmp_path):
    path = tmp_path / "plot.db"
    app = create_app(AppConfig(base_dir=tmp_path, sqlite_path=str(path)), local_token="fixture")
    with TestClient(app) as client:
        now = int(time.time())
        with sqlite3.connect(path) as db:
            db.executemany(
                "INSERT INTO metric_samples (module_id, metric_key, numeric_value, status, recorded_at) VALUES ('m', ?, ?, 'ok', ?)",
                ((key, i, now - 100 + i) for i in range(80) for key in ("x", "y")),
            )
        route = "/api/v1/history/m?metric_key=x&hours=168"
        headers = {"X-Local-Token": "fixture"}
        raw = client.get(route, headers=headers).json()
        assert set(raw) == {"module_id", "metric_key", "points"} and len(raw["points"]) == 80
        plot = client.get(route + "&sum_key=y&max_points=10", headers=headers).json()
        assert plot["sample_count"] == 80
        assert len(plot["points"]) <= 10 and plot["points"][-1]["numeric_value"] == 158
        assert client.get(route + "&max_points=3", headers=headers).status_code == 422
        assert client.get(route + "&max_points=10").status_code == 401


def test_daily_net_keeps_midnight_month_rollover_and_whole_missing_day():
    start = datetime(2026, 3, 31, 10)
    rows = []
    for day, values in [(0, [145, 150]), (1, [1, 4]), (3, [10, 12])]:
        for minute, value in enumerate(values):
            rows.append((int((start + timedelta(days=day, minutes=minute)).timestamp()), value, "ok", "m"))
    result = plot_history(rows, ["m"], 4, "monthly", None)
    assert [p["numeric_value"] for p in result["points"]] == [5, 3, 2]
    assert "break_before" not in result["points"][1]
    assert result["points"][2]["break_before"]
