from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.core.config import AppConfig
from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.scheduler import MonitorScheduler, StoredModuleSnapshot
from backend.core.schema import CollectionDiagnostics, CollectionResult, ModuleSnapshot, ModuleStatus
from backend.core.secret_store import InMemoryMasterKeyProvider, SecretStore
from backend.core.storage import AsyncStorage
from backend.core.ws_hub import WebSocketHub
from backend.main import create_app


def _snapshot(module_id: str, status: ModuleStatus = ModuleStatus.OK) -> ModuleSnapshot:
    return ModuleSnapshot.model_validate({
        "module_id": module_id, "name": module_id, "category": "agency", "status": status,
        "updated_at": int(time.time()), "poll_interval_sec": 180,
        "summary": {"badge_label": "状态", "badge_value": "测试"},
        "detail": {
            "metrics": [{"key": "balance", "label": "余额", "value": "10", "numeric_value": 10}],
            "chart_series_keys": ["balance"],
        },
    })


class _RestorePlugin(BaseMonitorPlugin):
    plugin_type = "restore_fixture"

    def __init__(self, module_id: str, *, break_restore: bool = False):
        super().__init__(module_id, module_id, {"category": "agency"}, None)
        self.break_restore = break_restore
        self.polled = asyncio.Event()

    def restore_snapshot(self, snapshot: ModuleSnapshot) -> None:
        if self.break_restore:
            raise RuntimeError("fixture-private-restore-error")

    async def poll(self) -> dict:
        self.polled.set()
        return _snapshot(self.module_id).model_dump()


@pytest.mark.asyncio
async def test_run_after_cache_restore_failure_preserves_auth_pause(tmp_path: Path, caplog):
    storage = AsyncStorage(tmp_path / "test.db")
    await storage.init()
    broken = _RestorePlugin("broken", break_restore=True)
    paused = _RestorePlugin("paused", break_restore=True)
    healthy = _RestorePlugin("healthy")
    scheduler = MonitorScheduler(
        [broken, paused, healthy], storage, WebSocketHub(),
        features_for=lambda plugin: ["fixture"] if plugin is healthy else [],
    )

    async def wait_for_snapshots() -> None:
        while not {"broken", "healthy"}.issubset({item.module_id for item in scheduler.get_snapshots()}):
            await asyncio.sleep(0.01)

    try:
        for plugin, status in ((broken, ModuleStatus.OK), (paused, ModuleStatus.AUTH_EXPIRED)):
            stored = StoredModuleSnapshot(
                plugin_type=plugin.plugin_type, snapshot=_snapshot(plugin.module_id, status),
                collection=CollectionDiagnostics(result=CollectionResult.SUCCESS),
                suspended=status == ModuleStatus.AUTH_EXPIRED, next_poll_at=time.time() + 3600,
            )
            await storage.set_kv(f"snapshot:{plugin.module_id}", stored.model_dump_json())
        await scheduler.start()
        await asyncio.wait_for(wait_for_snapshots(), timeout=3)
        assert broken.polled.is_set() and healthy.polled.is_set()
        assert not paused.polled.is_set()
        await scheduler.stop()
        snapshots = {snapshot.module_id: snapshot for snapshot in scheduler.get_snapshots()}
        assert snapshots["paused"].status == ModuleStatus.AUTH_EXPIRED
        assert snapshots["paused"].detail.collection.paused
        assert snapshots["healthy"].detail.features == ["fixture"]
        assert "features" not in snapshots["healthy"].to_summary().model_dump()
        assert "fixture-private-restore-error" not in caplog.text
    finally:
        await scheduler.stop()
        await storage.close()


def test_failed_module_visible_without_polling_and_retains_history(tmp_path: Path):
    db_path = tmp_path / "test.db"
    async def seed() -> None:
        storage = AsyncStorage(db_path)
        await storage.init()
        try:
            snapshot = _snapshot("missing")
            row = StoredModuleSnapshot(
                plugin_type="not_installed", snapshot=snapshot,
                collection=CollectionDiagnostics(result=CollectionResult.SUCCESS),
            )
            await storage.set_kv("snapshot:missing", row.model_dump_json())
            await storage.record_metrics("missing", snapshot.detail.metrics, snapshot.updated_at)
        finally:
            await storage.close()

    asyncio.run(seed())
    config = AppConfig(base_dir=tmp_path, sqlite_path=str(db_path), modules=[
        {"module_id": "missing", "name": "无效代理", "type": "not_installed", "category": "agency"},
        {"module_id": "healthy", "name": "隔离节点", "type": "mock", "category": "server", "poll_interval_sec": 1},
    ])
    store = SecretStore(tmp_path / "isolated.enc", InMemoryMasterKeyProvider())
    headers = {"X-Local-Token": "fixture"}
    with TestClient(create_app(config, local_token="fixture", secret_store=store)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        snapshot = client.get("/api/v1/snapshot", headers=headers).json()
        failed = next(module for module in snapshot["modules"] if module["module_id"] == "missing")
        assert failed["status"] == "error" and failed["summary"]["badge_value"] == "加载失败"
        assert failed["detail"]["collection"]["paused"] and failed["detail"]["collection"]["next_poll_at"] is None
        assert failed["detail"]["chart_series_keys"] == ["balance"]
        assert failed["detail"]["metrics"][0]["numeric_value"] is None
        assert snapshot["global_stats"]["agency_configured_total"] == 1
        assert snapshot["global_stats"]["agency_collected_ok"] == 0
        assert not client.post("/api/v1/modules/missing/action", headers=headers,
                               json={"action_id": "force_poll"}).json()["ok"]
        assert client.post("/api/v1/system/poll-all", headers=headers).json()["ok"]
        updated = client.get("/api/v1/snapshot", headers=headers).json()["modules"]
        assert next(module for module in updated if module["module_id"] == "healthy")["status"] == "ok"
        assert next(module for module in updated if module["module_id"] == "missing")["status"] == "error"
        history = client.get("/api/v1/history/missing", params={"metric_key": "balance"}, headers=headers).json()
        assert [point["numeric_value"] for point in history["points"]] == [10]
        assert set(client.app.state.daily_report.module_ids) == {"healthy", "missing"}
        incidents = client.get("/api/v1/incidents", headers=headers).json()["incidents"]
        (failure,) = [row for row in incidents if row["module_id"] == "missing"]
        assert failure["fingerprint"] == "module_load_failed" and failure["resolved_at"] is None
        assert client.post("/api/v1/modules/missing/action", headers=headers, json={
            "action_id": "dismiss_alert", "payload": {"key": failed["summary"]["alert_key"]},
        }).json()["ok"]

    with TestClient(create_app(config, local_token="fixture", secret_store=store)) as restarted:
        incidents = restarted.get("/api/v1/incidents", headers=headers).json()["incidents"]
        (same,) = [row for row in incidents if row["module_id"] == "missing"]
        assert same["id"] == failure["id"] and same["occurrences"] == 1 and same["dismissed_at"]

    config.modules[0]["type"] = "mock"
    with TestClient(create_app(config, local_token="fixture", secret_store=store)) as repaired:
        rows = repaired.get("/api/v1/incidents", headers=headers).json()["incidents"]
        assert next(row for row in rows if row["id"] == failure["id"])["resolved_at"] is not None
