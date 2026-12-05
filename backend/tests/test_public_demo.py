from pathlib import Path
import shutil

from fastapi.testclient import TestClient

from backend.core.config import load_app_config
from backend.main import create_app


def test_default_demo_and_price_history_without_remote_network(tmp_path, monkeypatch):
    """Exercise the same YAML shipped by the installer and forbid real probes."""
    from backend.plugins import https_probe, server_ssh_probe, website_monitor

    async def unexpected_network(*args, **kwargs):
        raise AssertionError("default demo attempted a real probe")

    monkeypatch.setattr(https_probe.HttpsProbePlugin, "poll", unexpected_network)
    monkeypatch.setattr(server_ssh_probe, "collect_ssh_resources", unexpected_network)
    monkeypatch.setattr(website_monitor.WebsiteMonitorPlugin, "poll", unexpected_network)
    config_dir = tmp_path / "config"
    shutil.copytree(Path("config"), config_dir, ignore=shutil.ignore_patterns("app.yaml", "modules.yaml"))
    config = load_app_config(config_dir=config_dir, base_dir=tmp_path)
    enabled = {item["type"] for item in config.modules if item.get("enabled", True)}
    assert enabled == {"mock", "demo_pricing", "demo_finance"}
    assert not any(w.enabled for w in config.alerting.webhooks)
    assert not config.alerting.daily_report.enabled

    headers = {"X-Local-Token": "test-local-token"}
    module = "/api/v1/modules/mock_agency_01"
    with TestClient(create_app(config, local_token="test-local-token")) as client:
        assert client.get("/api/v1/snapshot").status_code == 401
        demo_ids = {item["module_id"] for item in config.modules if item.get("enabled", True)}
        assert {"mock_https_01", "mock_business_01", "mock_http_resource_01", "mock_custom_01"} <= demo_ids
        for module_id in demo_ids:
            response = client.post(
                f"/api/v1/modules/{module_id}/action", headers=headers, json={"action_id": "force_poll"},
            )
            assert response.status_code == 200
        snapshot = client.get("/api/v1/snapshot", headers=headers).json()
        assert {m["module_id"] for m in snapshot["modules"]} == demo_ids
        assert all("演示数据" in m["name"] for m in snapshot["modules"])
        https = next(m for m in snapshot["modules"] if m["module_id"] == "mock_https_01")
        assert https["detail"]["site_check"]["url"] == "https://example.invalid/"
        snapshots = {module["module_id"]: module for module in snapshot["modules"]}
        http_keys = {metric["key"] for metric in snapshots["mock_http_resource_01"]["detail"]["metrics"]}
        assert {"cpu", "memory", "disk", "probe_source"} <= http_keys
        assert "ssh_status" not in http_keys
        assert any(metric["key"] == "ssh_status" for metric in snapshots["mock_server_01"]["detail"]["metrics"])
        for module_id, metric_key in (
            ("mock_http_resource_01", "cpu"), ("mock_website_01", "response_ms"),
            ("mock_custom_01", "queued_tasks"), ("mock_agency_01", "balance"),
        ):
            assert "demo-history" in snapshots[module_id]["detail"]["features"]
            route = f"/api/v1/history/{module_id}?metric_key={metric_key}"
            points = client.get(route, headers=headers).json()["points"]
            assert 140 <= len(points)
            assert points[-1]["recorded_at"] - points[0]["recorded_at"] >= 23 * 3600
            assert len(client.get(route + "&hours=168", headers=headers).json()["points"]) < 20
        assert client.get("/api/v1/incidents", headers=headers).json()["incidents"] == []
        assert snapshot["global_stats"]["finance_configured_total"] == 1
        report = client.post("/api/v1/system/daily-report/preview", headers=headers)
        assert report.status_code == 200
        for _ in range(2):
            assert client.post(module + "/price-catalog", headers=headers).status_code == 200
        history = client.get(module + "/price-history?changed_only=true", headers=headers)
        assert history.status_code == 200
        assert "24.00" in history.text


def test_every_built_in_has_a_read_only_demo(tmp_path):
    config = load_app_config(tmp_path / "config", tmp_path)
    headers = {"X-Local-Token": "test-local-token"}
    with TestClient(create_app(config, local_token="test-local-token")) as client:
        assert client.get("/api/v1/setup/demo/website").status_code == 401
        inventory = client.get("/api/v1/setup", headers=headers).json()
        expected_metrics = {
            "website": "http_status",
            "https_probe": "result",
            "server_node": "disk",
            "agency_demo": "new_users_month",
            "mock": "cpu",
            "demo_pricing": "balance",
            "demo_finance": "finance_gateway_balance",
        }
        for plugin in inventory["builtins"]:
            plugin_type = plugin["type"]
            response = client.get(f"/api/v1/setup/demo/{plugin_type}?category=server", headers=headers)
            assert response.status_code == 200
            demo = response.json()
            assert demo["name"] == "演示数据"
            assert (plugin["category"] or "server") == demo["category"]
            assert expected_metrics[plugin_type] in {metric["key"] for metric in demo["detail"]["metrics"]}
        assert client.get("/api/v1/setup/demo/nonexistent", headers=headers).status_code == 404
        assert client.get("/api/v1/setup", headers=headers).json()["revision"] == inventory["revision"]
        assert client.get("/api/v1/history/plugin-demo?metric_key=cpu", headers=headers).json()["points"] == []
