from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from backend.core.alert_router import AlertRouter
from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.scheduler import MonitorScheduler, StoredModuleSnapshot
from backend.core.schema import (
    AlertLevel, CollectionDiagnostics, IncidentObservation, MetricItem, ModuleCategory,
    ModuleDetail, ModuleSnapshot, ModuleSummary,
)
from backend.core.secret_store import InMemoryMasterKeyProvider, SecretStore
from backend.core.storage import AsyncStorage
from backend.core.ws_hub import WebSocketHub
from backend.plugins.website_monitor import WebsiteMonitorPlugin


MODULE_ID = "restart_fixture"
SNAPSHOT_KEY = f"snapshot:{MODULE_ID}"
SECRET = "fixture-secret-never-persist-in-snapshot"


class RestartPlugin(BaseMonitorPlugin):
    plugin_type = "restart_fixture"

    def __init__(self, interval: int, *, warn: bool = False, secret_store: SecretStore | None = None):
        super().__init__(MODULE_ID, "采集节点", {"category": "server", "poll_interval_sec": interval}, secret_store)
        self.calls = 0
        self.warn = warn
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None

    async def poll(self) -> dict:
        self.calls += 1
        self.started.set()
        if self.release is not None:
            await self.release.wait()
        credential = self.secret_store.get_secret(self.module_id, "probe_token") if self.secret_store else None
        return ModuleSnapshot(
            module_id=self.module_id, name=self.name, category="server",
            status="warn" if self.warn else "ok", updated_at=int(time.time()),
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="CPU", badge_value="95%" if self.warn else "30%",
                alert_level="warn" if self.warn else "ok",
                alert_msg=("CPU 偏高 " + (credential or "")).strip() if self.warn else None,
                alert_fingerprint="resource_warn" if self.warn else None,
            ),
            detail=ModuleDetail(metrics=[MetricItem(
                key="cpu", label="CPU", value="95%" if self.warn else "30%",
                numeric_value=95 if self.warn else 30, status="warn" if self.warn else "ok",
            )], chart_series_keys=["cpu"], raw_error=credential),
        ).model_dump(mode="json")


class RecordingHub(WebSocketHub):
    def __init__(self):
        super().__init__()
        self.completed = asyncio.Queue[ModuleSnapshot]()

    async def broadcast_snapshot(self, snapshot, global_stats, alert=None, **kwargs):
        await super().broadcast_snapshot(snapshot, global_stats, alert, **kwargs)
        if kwargs.get("collection_id"):
            self.completed.put_nowait(snapshot)


@asynccontextmanager
async def runtime(db: Path, plugin: BaseMonitorPlugin) -> AsyncIterator[tuple[MonitorScheduler, AsyncStorage, RecordingHub]]:
    storage = AsyncStorage(db)
    await storage.init()
    hub = RecordingHub()
    scheduler = MonitorScheduler(
        [plugin], storage, hub, alert_router=AlertRouter(storage, desktop_notify=False),
        secret_store=plugin.secret_store,
    )
    try:
        await scheduler.start()
        yield scheduler, storage, hub
    finally:
        await scheduler.stop()
        await storage.close()


@pytest.mark.asyncio
async def test_restore_waits_until_due_and_only_a_real_poll_can_recover(tmp_path: Path) -> None:
    db = tmp_path / "restore.db"
    first = RestartPlugin(2, warn=True)
    async with runtime(db, first) as (scheduler, storage, hub):
        completed = await asyncio.wait_for(hub.completed.get(), 3)
        assert completed.summary.alert_key
        response = await scheduler.execute_action(MODULE_ID, "dismiss_alert", {"key": completed.summary.alert_key})
        assert response["ok"]
        baseline, = scheduler.get_snapshots()
        assert baseline.detail.collection is not None
        next_poll = baseline.detail.collection.next_poll_at
        assert next_poll is not None
        saved_incident, = await storage.list_incidents()
        saved_history = await storage.query_history(MODULE_ID, "cpu")
        saved_alerts = await storage.list_alerts()
        assert len(saved_history) == 1 and len(saved_alerts) == 1

    second = RestartPlugin(2)
    async with runtime(db, second) as (scheduler, storage, hub):
        restored, = scheduler.get_snapshots()
        assert restored.status == "warn" and restored.summary.alert_dismissed
        assert restored.updated_at == baseline.updated_at
        assert restored.detail.metrics == baseline.detail.metrics
        assert restored.detail.collection is not None
        assert restored.detail.collection.restored
        assert restored.detail.collection.next_poll_at == pytest.approx(next_poll, abs=.02)
        assert not restored.detail.collection.in_progress
        await asyncio.sleep(.05)
        assert second.calls == 0 and hub.completed.empty()
        assert (await storage.list_incidents()) == [saved_incident]
        assert (await storage.query_history(MODULE_ID, "cpu")) == saved_history
        assert (await storage.list_alerts()) == saved_alerts

        recovered = await asyncio.wait_for(hub.completed.get(), 4)
        assert recovered.status == "ok" and second.calls == 1
        assert not recovered.detail.collection.restored
        assert recovered.updated_at >= int(next_poll)
        recovered_incident, = await storage.list_incidents()
        assert recovered_incident.id == saved_incident.id
        assert recovered_incident.occurrences == saved_incident.occurrences
        assert recovered_incident.resolved_at == recovered.updated_at
        assert (await storage.query_history(MODULE_ID, "cpu"))[:-1] == saved_history


@pytest.mark.asyncio
async def test_overdue_snapshot_refreshes_once_and_force_poll_preserves_history(tmp_path: Path) -> None:
    db = tmp_path / "overdue.db"
    async with runtime(db, RestartPlugin(60)) as (_, _, hub):
        await asyncio.wait_for(hub.completed.get(), 3)

    storage = AsyncStorage(db)
    await storage.init()
    try:
        record = json.loads(await storage.get_kv(SNAPSHOT_KEY))
        record["next_poll_at"] = time.time() - 10
        await storage.set_kv(SNAPSHOT_KEY, json.dumps(record))
    finally:
        await storage.close()

    second = RestartPlugin(60)
    async with runtime(db, second) as (scheduler, storage, hub):
        await asyncio.wait_for(hub.completed.get(), 3)
        assert second.calls == 1
        (current,) = scheduler.get_snapshots()
        assert current.detail.collection is not None
        assert current.detail.collection.next_poll_at > time.time() + 55
        assert (await scheduler.execute_action(MODULE_ID, "force_poll", {}))["ok"]
        assert second.calls == 2
        assert len(await storage.query_history(MODULE_ID, "cpu")) == 3


@pytest.mark.parametrize("cached", [None, "{bad-json"])
@pytest.mark.asyncio
async def test_legacy_or_corrupt_snapshot_polls_without_waiting(tmp_path: Path, cached: str | None) -> None:
    db = tmp_path / "fallback.db"
    storage = AsyncStorage(db)
    await storage.init()
    try:
        await storage.set_kv(f"collection:{MODULE_ID}", json.dumps({
            "result": "success", "last_success_at": int(time.time()), "next_poll_at": time.time() + 3600,
        }))
        if cached is not None:
            await storage.set_kv(SNAPSHOT_KEY, cached)
    finally:
        await storage.close()

    plugin = RestartPlugin(3600)
    async with runtime(db, plugin) as (_, storage, hub):
        await asyncio.wait_for(hub.completed.get(), 3)
        assert plugin.calls == 1
        assert json.loads(await storage.get_kv(SNAPSHOT_KEY))["snapshot"]["status"] == "ok"


@pytest.mark.asyncio
async def test_persisted_snapshot_excludes_credentials(tmp_path: Path) -> None:
    store = SecretStore(tmp_path / "secrets.enc", InMemoryMasterKeyProvider())
    store.set_secret(MODULE_ID, "probe_token", SECRET)
    db = tmp_path / "secrets.db"
    async with runtime(db, RestartPlugin(60, warn=True, secret_store=store)) as (_, storage, hub):
        await asyncio.wait_for(hub.completed.get(), 3)
        raw = await storage.get_kv(SNAPSHOT_KEY)
        assert raw is not None and SECRET not in raw
        assert "CPU 偏高" in raw

    async with runtime(db, RestartPlugin(60, secret_store=store)) as (scheduler, _, hub):
        restored, = scheduler.get_snapshots()
        assert restored.status == "warn"
        assert SECRET not in restored.model_dump_json()
        assert hub.completed.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize(("fingerprint", "legacy", "raw", "safe"), [
    ("keyword_missing", "响应体缺失关键词「fixture-private」（防假活校验失败）",
     "Keyword 'fixture-private' not found in response body", "响应体缺少配置的关键词"),
    ("http_error", "HTTP 连接异常: ConnectError；SSL 证书校验失败（fixture-private:8443）",
     "ConnectError | SSLCertVerificationError: fixture-private", "SSL 证书校验失败"),
    ("status_mismatch", "HTTP 状态码异常: 502",
     "Expected status in [200], got 502 | SSL handshake timeout after 5s for fixture-private:8443",
     "HTTP 状态码异常: 502"),
])
async def test_website_upgrade_hides_old_alerts_and_preserves_history(tmp_path, fingerprint, legacy, raw, safe):
    db = tmp_path / "website.db"
    now = int(time.time())
    snapshot = ModuleSnapshot(
        module_id=MODULE_ID, name="网站", category="website", status="error", updated_at=now,
        poll_interval_sec=60,
        summary=ModuleSummary(badge_label="HTTP", badge_value="502", alert_level="error",
                              alert_msg=legacy, alert_fingerprint=fingerprint),
        detail=ModuleDetail(metrics=[], raw_error=raw),
    )
    cached = StoredModuleSnapshot(
        plugin_type="website", snapshot=snapshot, next_poll_at=now + 60,
        collection=CollectionDiagnostics(result="collection_failed", reason=legacy),
    )
    storage = AsyncStorage(db)
    await storage.init()
    try:
        await storage.set_kv(SNAPSHOT_KEY, cached.model_dump_json())
        alert = await storage.insert_alert(MODULE_ID, ModuleCategory.WEBSITE, AlertLevel.ERROR, fingerprint, legacy, now)
        incident, = await storage.sync_incidents(MODULE_ID, ModuleCategory.WEBSITE, [
            IncidentObservation(fingerprint=fingerprint, level=AlertLevel.ERROR, message=legacy),
        ], now)
    finally:
        await storage.close()

    plugin = WebsiteMonitorPlugin(MODULE_ID, "网站", {"category": "website", "poll_interval_sec": 60}, None)
    async with runtime(db, plugin) as (scheduler, storage, hub):
        restored, = scheduler.get_snapshots()
        assert hub.completed.empty() and restored.detail.collection.restored
        assert restored.summary.alert_msg == restored.detail.collection.reason == safe
        assert restored.detail.raw_error is None and "fixture-private" not in restored.model_dump_json()
        old_alert, = await storage.list_alerts()
        old_incident, = await storage.list_incidents()
        assert (old_alert.id, old_alert.created_at, old_alert.message) == (alert.id, now, safe)
        assert (old_incident.id, old_incident.occurrences, old_incident.message) == (incident.id, 1, safe)


@pytest.mark.asyncio
async def test_expired_snapshot_keeps_metrics_until_an_in_flight_poll_completes(tmp_path: Path) -> None:
    db = tmp_path / "stale.db"
    async with runtime(db, RestartPlugin(60)) as (_, storage, hub):
        await asyncio.wait_for(hub.completed.get(), 3)
        record = json.loads(await storage.get_kv(SNAPSHOT_KEY))
        record["snapshot"]["updated_at"] = int(time.time()) - 300
        record["next_poll_at"] = time.time() - 5
        await storage.set_kv(SNAPSHOT_KEY, json.dumps(record))

    plugin = RestartPlugin(60)
    plugin.release = asyncio.Event()
    async with runtime(db, plugin) as (scheduler, storage, hub):
        await asyncio.wait_for(plugin.started.wait(), 3)
        restored, = scheduler.get_snapshots()
        assert restored.status == "stale" and restored.detail.metrics[0].numeric_value == 30
        assert restored.detail.collection.restored and restored.detail.collection.in_progress
        assert len(await storage.query_history(MODULE_ID, "cpu")) == 1
        assert not await storage.list_incidents()
        plugin.release.set()
        completed = await asyncio.wait_for(hub.completed.get(), 3)
        assert completed.status == "ok" and not completed.detail.collection.in_progress
        assert not await storage.list_incidents()


@pytest.mark.asyncio
async def test_legacy_suspension_does_not_generate_a_boot_incident(tmp_path: Path) -> None:
    db = tmp_path / "legacy-suspended.db"
    storage = AsyncStorage(db)
    await storage.init()
    try:
        await storage.set_kv(f"suspended:{MODULE_ID}", json.dumps({
            "suspended": True, "updated_at": int(time.time()), "category": "server",
        }))
    finally:
        await storage.close()
    plugin = RestartPlugin(60)
    async with runtime(db, plugin) as (scheduler, storage, hub):
        restored, = scheduler.get_snapshots()
        assert restored.status == "auth_expired" and restored.detail.collection.paused
        assert restored.detail.collection.next_poll_at is None
        assert not await storage.list_incidents() and not await storage.list_alerts()
        assert plugin.calls == 0 and hub.completed.empty()
