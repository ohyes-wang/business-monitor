from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.core.config import AppConfig
from backend.core.secret_store import InMemoryMasterKeyProvider, SecretStore
from backend.main import create_app


READ_TOKEN = "read-token-for-tests"
LOCAL_TOKEN = "desktop-control-token-for-tests"
READ = {"Authorization": f"Bearer {READ_TOKEN}"}
LOCAL = {"X-Local-Token": LOCAL_TOKEN}
API = "/api/v1/integrations"


def _app(tmp_path: Path, *, host: str = "127.0.0.1", modules: list[dict] | None = None):
    return create_app(
        AppConfig(base_dir=tmp_path, host=host, modules=modules or []),
        local_token=LOCAL_TOKEN,
        secret_store=SecretStore(tmp_path / "secrets.enc", InMemoryMasterKeyProvider()),
    )


@pytest.mark.parametrize("setting,host", [(None, "127.0.0.1"), (LOCAL_TOKEN, "127.0.0.1"), (READ_TOKEN, "0.0.0.0")])
def test_read_routes_need_a_separate_token_on_the_loopback_listener(tmp_path, monkeypatch, setting, host):
    if setting is None:
        monkeypatch.delenv("MONITOR_READ_TOKEN", raising=False)
    else:
        monkeypatch.setenv("MONITOR_READ_TOKEN", setting)
    with TestClient(_app(tmp_path, host=host), client=("127.0.0.1", 50123)) as client:
        assert client.get(f"{API}/capabilities", headers=READ).status_code == 404
        assert client.get("/api/v1/snapshot", headers=LOCAL).status_code == 200


def test_read_router_rejects_non_loopback_peers_even_with_token(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_READ_TOKEN", READ_TOKEN)
    with TestClient(_app(tmp_path), client=("192.0.2.18", 50123)) as client:
        response = client.get(f"{API}/capabilities", headers={**READ, "X-Forwarded-For": "127.0.0.1"})
        assert response.status_code == 403


def test_read_routes_only_expose_selected_metrics_and_have_no_control_privileges(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_READ_TOKEN", READ_TOKEN)
    modules = [
        {"module_id": "public", "type": "mock", "category": "server", "name": "name-is-private",
         "export_metric_keys": ["cpu"]},
        {"module_id": "no-export", "type": "mock", "category": "server"},
        {"module_id": "disabled", "type": "mock", "category": "server", "enabled": False,
         "export_metric_keys": ["cpu"]},
        {"module_id": "duplicate", "type": "mock", "category": "server", "export_metric_keys": ["cpu"]},
        {"module_id": "duplicate", "type": "mock", "category": "server", "export_metric_keys": ["memory"]},
    ]
    with TestClient(_app(tmp_path, modules=modules), client=("::ffff:127.0.0.1", 50123)) as client:
        assert client.get(f"{API}/capabilities").status_code == 401
        assert client.get(f"{API}/snapshot", headers=LOCAL).status_code == 401
        assert client.get(f"{API}/snapshot", headers={"Authorization": f"Bearer {LOCAL_TOKEN}"}).status_code == 401
        assert client.get(f"{API}/snapshot", params={"token": READ_TOKEN}).status_code == 401
        capabilities = client.get(f"{API}/capabilities", headers=READ)
        assert capabilities.status_code == 200
        assert capabilities.json()["api_version"] == capabilities.json()["plugin_api_version"] == 1
        assert capabilities.headers["Cache-Control"] == "no-store"

        for module_id in ("public", "no-export"):
            action = f"/api/v1/modules/{module_id}/action"
            assert client.post(action, json={"action_id": "force_poll"}, headers=READ).status_code == 401
            assert client.post(action, json={"action_id": "force_poll"}, headers=LOCAL).json()["ok"]
        assert client.get("/api/v1/snapshot", headers={"X-Local-Token": READ_TOKEN}).status_code == 401
        assert client.post(f"{API}/snapshot", headers=READ).status_code == 405

        snapshot = client.get(f"{API}/snapshot", headers=READ).json()
        assert list(snapshot) == ["modules"]
        public, = snapshot["modules"]
        assert set(public) == {"module_id", "category", "status", "updated_at", "metrics"}
        assert public["module_id"] == "public"
        cpu, = public["metrics"]
        assert set(cpu) == {"key", "numeric_value", "status"}
        assert cpu["key"] == "cpu"
        assert cpu["numeric_value"] > 0
        assert "name-is-private" not in str(snapshot)

        for module_id, metric in (("public", "memory"), ("no-export", "cpu"), ("disabled", "cpu"), ("duplicate", "cpu")):
            denied = client.get(f"{API}/history/{module_id}", params={"metric_key": metric}, headers=READ)
            assert denied.status_code == 404
        path = f"{API}/history/public"
        history = client.get(path, params={"metric_key": "cpu", "hours": 1}, headers=READ).json()
        assert set(history) == {"module_id", "metric_key", "points"}
        latest = history["points"][-1]
        assert latest["numeric_value"] == cpu["numeric_value"]
        assert latest["recorded_at"] == public["updated_at"]
        reduced = client.get(path, params={"metric_key": "cpu", "max_points": 4}, headers=READ).json()
        assert reduced["sample_count"] == len(history["points"])
        assert len(reduced["points"]) <= 4
        assert client.get(path, params={"metric_key": "cpu", "max_points": 4097}, headers=READ).status_code == 422


def test_public_sdk_plugin_exports_numbers_and_never_forwards_private_action_data(tmp_path, monkeypatch):
    plugins = tmp_path / "external"
    plugins.mkdir()
    (plugins / "guest.py").write_text(
        """from time import time
from backend.plugin_api import (
    PLUGIN_API_VERSION, BaseMonitorPlugin, MetricItem, ModuleAction, ModuleDetail, ModuleSnapshot, ModuleSummary,
)


class GuestPlugin(BaseMonitorPlugin):
    plugin_api_version = PLUGIN_API_VERSION
    plugin_type = "sdk_guest"

    async def poll(self):
        bad = self.module_id == "wrong-owner"
        secret = self.secret_store.get_secret(self.module_id, "token") or ""
        return ModuleSnapshot(
            module_id="guest" if bad else self.module_id, category="custom", name=self.name, status="ok",
            updated_at=int(time()), poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(badge_label="Reading", badge_value=secret),
            detail=ModuleDetail(metrics=[MetricItem(key="reading", label="Reading", value=secret,
                                                    numeric_value=999 if bad else 0)]),
            actions=[ModuleAction(id="query_details", label="Query details")],
        ).model_dump(mode="json")

    async def handle_action(self, action_id, payload):
        secret = self.secret_store.get_secret(self.module_id, "token")
        if action_id == "broken":
            raise RuntimeError(secret)
        return {"ok": False, "message": "Session " + secret, "raw_payload": {"token": secret}}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("MONITOR_READ_TOKEN", READ_TOKEN)
    monkeypatch.setenv("MONITOR_PLUGINS_DIR", str(plugins))
    private_credential = "guest-private-credential-test"
    store = SecretStore(tmp_path / "secrets.enc", InMemoryMasterKeyProvider())
    store.set_secret("guest", "token", private_credential)
    config = AppConfig(base_dir=tmp_path, modules=[{
        "module_id": "guest", "type": "sdk_guest", "category": "custom", "export_metric_keys": ["reading"],
    }, {"module_id": "wrong-owner", "type": "sdk_guest", "category": "custom"}])
    with TestClient(create_app(config, local_token=LOCAL_TOKEN, secret_store=store), client=("::1", 50123)) as client:
        action = "/api/v1/modules/guest/action"
        assert client.post(action, json={"action_id": "force_poll"}, headers=LOCAL).json()["ok"]
        client.post("/api/v1/modules/wrong-owner/action", json={"action_id": "force_poll"}, headers=LOCAL)
        desktop = client.get("/api/v1/snapshot", headers=LOCAL)
        assert desktop.status_code == 200
        assert private_credential not in desktop.text
        modules = {m["module_id"]: m for m in desktop.json()["modules"]}
        assert modules["guest"]["status"] == "ok" and modules["wrong-owner"]["status"] == "error"
        history = client.get(f"{API}/history/guest", params={"metric_key": "reading"}, headers=READ).json()
        assert history["points"] and all(point["numeric_value"] == 0 for point in history["points"])
        with client.websocket_connect(f"/ws?channel=detail&token={LOCAL_TOKEN}") as connection:
            assert private_credential not in str(connection.receive_json())
        result = client.post(action, json={"action_id": "query_details"}, headers=LOCAL).json()
        assert set(result) == {"ok", "message"}
        assert private_credential not in result["message"]
        assert client.post(action, json={"action_id": "broken"}, headers=LOCAL).json() == {
            "ok": False, "message": "插件操作执行失败",
        }
        reading, = client.get(f"{API}/snapshot", headers=READ).json()["modules"][0]["metrics"]
        assert reading == {"key": "reading", "numeric_value": 0, "status": "ok"}
