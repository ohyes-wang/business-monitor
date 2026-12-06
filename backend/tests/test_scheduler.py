from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict

import httpx
import pytest

from backend.core.alert_router import AlertRouter
from backend.core.config import WebhookConfig
from backend.core.notifier import WebhookNotifier
from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.scheduler import MonitorScheduler
from backend.core.schema import ModuleSnapshot, ModuleStatus
from backend.core.storage import AsyncStorage
from backend.core.ws_hub import WebSocketHub


class DummyPlugin(BaseMonitorPlugin):
    plugin_type = "dummy"

    def __init__(self, module_id: str, name: str, config: Dict[str, Any], secret_store: Any = None):
        super().__init__(module_id, name, config, secret_store)
        self.calls = 0
        self.mode: str = config.get("mode", "ok")
        self.call_times: list[float] = []

    async def poll(self) -> Dict[str, Any]:
        self.calls += 1
        self.call_times.append(time.monotonic())
        if self.mode == "timeout":
            await asyncio.sleep(self.timeout_sec + 1.0)
        if self.mode == "error":
            raise RuntimeError("boom")
        status = ModuleStatus.AUTH_EXPIRED.value if self.mode == "auth_expired" else ModuleStatus.OK.value
        return {
            "module_id": self.module_id,
            "category": self.config.get("category", "server"),
            "name": self.name,
            "status": status,
            "updated_at": int(time.time()),
            "poll_interval_sec": max(1, int(self.poll_interval_sec)),
            "summary": {
                "badge_label": "状态",
                "badge_value": status,
                "sub_text": "test",
                "alert_level": "error" if status == "auth_expired" else "ok",
                "alert_msg": "auth expired" if status == "auth_expired" else None,
            },
            "detail": {"metrics": [], "chart_series_keys": [], "raw_error": None},
            "actions": [],
        }

    async def handle_action(self, action_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if action_id == "recover":
            self.mode = "ok"
            return {"ok": True, "resume_polling": True}
        return await super().handle_action(action_id, payload)


class RecordingPlugin(DummyPlugin):
    async def poll(self) -> dict:
        snapshot = await super().poll()
        snapshot["detail"]["metrics"] = [
            {"key": "sample", "label": "样本", "value": str(self.calls), "numeric_value": self.calls},
        ]
        return snapshot


@pytest.mark.asyncio
async def test_external_fingerprint_is_opaque_before_every_output(tmp_path, monkeypatch):
    plugin = DummyPlugin("guest", "Guest", {"category": "custom"})
    plugin.external_plugin = True
    raw_fingerprint = "synthetic-" + "credential-123"

    async def poll():
        data = await DummyPlugin.poll(plugin)
        data["status"] = "warn"
        data["summary"].update(alert_fingerprint=raw_fingerprint, alert_level="warn", alert_msg="test warning")
        return data

    monkeypatch.setattr(plugin, "poll", poll)
    deliveries = []
    notifier = WebhookNotifier([WebhookConfig(name="test", enabled=True, url="http://localhost", template="generic")])

    async def receive(client, url, *, json):
        deliveries.append(json)
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", receive)
    db_path = tmp_path / "monitor.db"
    storage = AsyncStorage(db_path)
    await storage.init()
    hub, viewer = WebSocketHub(), FixtureSocket()
    scheduler = MonitorScheduler([plugin], storage, hub, AlertRouter(storage, notifier, desktop_notify=False))
    try:
        await hub.connect(viewer, "detail")
        snapshot = await scheduler.trigger_poll("guest")
        opaque = snapshot.summary.alert_fingerprint
        assert re.fullmatch(r"plugin:[0-9a-f]{64}", opaque)
        assert raw_fingerprint not in snapshot.model_dump_json()
        assert (await scheduler.trigger_poll("guest")).summary.alert_fingerprint == opaque
        assert [event["fingerprint"] for event in deliveries] == [opaque]
        assert [event.fingerprint for event in await storage.list_alerts()] == [opaque]
        incident, = await storage.list_incidents()
        assert (incident.fingerprint, incident.occurrences) == (opaque, 2)
        frames = [await asyncio.wait_for(viewer.frames.get(), 2) for _ in range(4)]
        assert raw_fingerprint not in json.dumps(frames + deliveries)
        assert raw_fingerprint not in (await storage.get_kv("snapshot:guest"))
        assert all(raw_fingerprint.encode() not in path.read_bytes() for path in tmp_path.glob("monitor.db*"))

        # Hash every plugin-supplied value, even one shaped like a previously generated ID.
        raw_fingerprint = opaque
        changed = await scheduler.trigger_poll("guest")
        assert changed.summary.alert_fingerprint != opaque
        assert len(deliveries) == 2
    finally:
        await hub.disconnect(viewer, "detail")
        await storage.close()


@pytest.mark.asyncio
async def test_external_server_metrics_do_not_create_derived_incidents(tmp_path, monkeypatch):
    plugin = DummyPlugin("guest-server", "Guest Server", {"category": "server"})
    plugin.external_plugin = True
    site_id = "synthetic-" + "site-private-123"
    failed = True

    async def poll():
        data = await DummyPlugin.poll(plugin)
        data["status"] = "warn" if failed else "ok"
        if failed:
            data["summary"].update(
                alert_fingerprint="availability", alert_level="warn", alert_msg="test warning",
            )
        data["detail"]["metrics"] = [
            {"key": f"site_{site_id}_result", "label": "Custom check", "value": "probe",
             "status": "warn" if failed else "ok"},
        ]
        return data

    monkeypatch.setattr(plugin, "poll", poll)
    storage = AsyncStorage(tmp_path / "monitor.db")
    await storage.init()
    scheduler = MonitorScheduler([plugin], storage, WebSocketHub())
    try:
        snapshot = await scheduler.trigger_poll("guest-server")
        first, = await storage.list_incidents()
        assert first.fingerprint == snapshot.summary.alert_fingerprint
        assert site_id not in first.model_dump_json().lower()
        interval, = await storage.incident_intervals("guest-server", 0, int(time.time()) + 1)
        assert interval["metric_keys"] == []
        repeated = await scheduler.trigger_poll("guest-server")
        assert repeated.summary.alert_key == snapshot.summary.alert_key
        again, = await storage.list_incidents()
        assert (again.id, again.occurrences) == (first.id, 2)
        failed = False
        await scheduler.trigger_poll("guest-server")
        recovered, = await storage.list_incidents()
        assert recovered.id == first.id
        assert recovered.resolved_at is not None
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_legacy_external_fingerprints_migrate_atomically_and_only_once(tmp_path):
    raw = "synthetic-" + "legacy-secret-456"
    plugin = DummyPlugin("removed", "Guest", {"category": "custom", "mode": "auth_expired"})
    plugin.plugin_type = "old_external"
    storage = AsyncStorage(tmp_path / "monitor.db")
    await storage.init()
    try:
        # Seed the schema using the previous version's behavior, including a pending suspension.
        original_poll = plugin.poll

        async def legacy_poll():
            data = await original_poll()
            data["summary"]["alert_fingerprint"] = raw
            return data

        plugin.poll = legacy_poll
        old = MonitorScheduler([plugin], storage, WebSocketHub())
        old_snapshot = await old.trigger_poll("removed")
        await storage.set_kv("alert-dismissed:removed", old_snapshot.summary.alert_key)
        old_incident, = await storage.list_incidents()
        await storage.insert_alert("builtin", old_snapshot.category, old_incident.level, "balance_warn", "test")
        async with storage.serialized_read() as db:
            async with db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cur:
                assert (await cur.fetchone())[0] == 0
        assert raw.encode() in storage.db_path.read_bytes()
        # Simulate interruption between the event update and the remaining migration.
        async with storage.serialized_read() as db:
            await db.execute("CREATE TRIGGER stop_migration BEFORE UPDATE OF fingerprint ON incidents "
                             "BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
        with pytest.raises(sqlite3.IntegrityError):
            await storage.prepare_external_fingerprints("removed")
        assert await storage.get_kv("external-fingerprint-v1:removed") is None
        assert {e.fingerprint for e in await storage.list_alerts()} == {raw, "balance_warn"}
        async with storage.serialized_read() as db:
            await db.execute("DROP TRIGGER stop_migration")

        # Deleted plugin files still leave a cached type, so startup can migrate their history.
        empty = MonitorScheduler([], storage, WebSocketHub(), builtin_plugin_types={"mock"})
        reader = sqlite3.connect(storage.db_path)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT fingerprint FROM incidents").fetchall()
            await empty.start()
            assert await storage.get_kv("migration:external-fingerprint-v1:checkpoint")
        finally:
            reader.close()
        await storage.checkpoint_migrated_fingerprints()
        assert not await storage.get_kv("migration:external-fingerprint-v1:checkpoint")
        assert all(raw.encode() not in path.read_bytes() for path in tmp_path.glob("monitor.db*"))
        await empty.stop()
        migrated, = await storage.list_incidents()
        opaque = migrated.fingerprint
        assert re.fullmatch(r"plugin:[0-9a-f]{64}", opaque)
        assert (migrated.id, migrated.occurrences) == (old_incident.id, old_incident.occurrences)
        assert {e.fingerprint for e in await storage.list_alerts()} == {opaque, "balance_warn"}
        for key in ("snapshot:removed", "suspended:removed"):
            value = await storage.get_kv(key)
            assert raw not in value and opaque in value
        plugin.external_plugin = True
        restored = MonitorScheduler([plugin], storage, WebSocketHub())
        await restored.start()
        try:
            snapshot, = restored.get_snapshots()
            assert snapshot.summary.alert_fingerprint == opaque
            assert snapshot.summary.alert_dismissed
            assert (await restored.trigger_poll("removed", resume=True)).summary.alert_fingerprint == opaque
            assert [i.id for i in await storage.list_incidents()] == [old_incident.id]
        finally:
            await restored.stop()
    finally:
        await storage.close()


class FixtureSocket:
    def __init__(self, *, blocked: bool = False):
        self.release = asyncio.Event()
        if not blocked:
            self.release.set()
        self.frames: asyncio.Queue[dict] = asyncio.Queue()
        self.closed = asyncio.Event()

    async def accept(self):
        pass

    async def send_json(self, payload):
        await self.release.wait()
        await self.frames.put(payload)

    async def close(self, code: int):
        assert code == 1013
        self.closed.set()


@pytest.mark.asyncio
async def test_blocked_socket_does_not_delay_other_clients_or_collection(tmp_path):
    storage = AsyncStorage(tmp_path / "slow-window.db")
    await storage.init()
    hub = WebSocketHub(send_timeout=1)
    slow, fast = FixtureSocket(blocked=True), FixtureSocket()
    plugins = [RecordingPlugin(name, name, {"category": "agency", "poll_interval_sec": 60}) for name in ("a", "b")]
    scheduler = MonitorScheduler(plugins, storage, hub)
    try:
        await hub.connect(slow, "detail")
        await hub.connect(fast, "detail")
        for _ in range(2):
            await asyncio.wait_for(scheduler.trigger_poll_all(), timeout=0.8)
        messages = [await asyncio.wait_for(fast.frames.get(), timeout=1) for _ in range(8)]
        for plugin in plugins:
            types = [m["type"] for m in messages if m.get("module_id", m.get("module", {}).get("module_id")) == plugin.module_id]
            assert types == ["collection_started", "snapshot_update"] * 2
            assert len(await storage.query_history(plugin.module_id, "sample")) == 2
        await asyncio.wait_for(slow.closed.wait(), timeout=2)
        assert hub.get_channel_counts()["detail"] == 1
    finally:
        await hub.disconnect(slow, "detail")
        await hub.disconnect(fast, "detail")
        await storage.close()


@pytest.mark.asyncio
async def test_worker_survives_two_storage_failures_without_replaying_samples(tmp_path, monkeypatch, caplog):
    storage = AsyncStorage(tmp_path / "transient.db")
    await storage.init()
    hub = WebSocketHub()
    viewer = FixtureSocket()
    await hub.connect(viewer, "detail")
    failing, healthy = [RecordingPlugin(name, name, {"category": "agency"}) for name in ("failing", "healthy")]
    failing.poll_interval_sec = healthy.poll_interval_sec = 0.08
    scheduler = MonitorScheduler([failing, healthy], storage, hub)
    original_sync = storage.sync_incidents
    failures = 0

    async def flaky_sync(module_id, *args, **kwargs):
        nonlocal failures
        if module_id == "failing" and kwargs.get("resolve_missing") and failures < 2:
            failures += 1
            raise sqlite3.OperationalError("fixture-private-storage-details")
        return await original_sync(module_id, *args, **kwargs)

    monkeypatch.setattr(storage, "sync_incidents", flaky_sync)
    diagnostics = []
    try:
        await scheduler.start()
        async with asyncio.timeout(3):
            while len(diagnostics) < 3:
                frame = await viewer.frames.get()
                if frame["type"] == "snapshot_update" and frame["module"]["module_id"] == "failing":
                    diagnostics.append(frame["module"]["detail"]["collection"])
        assert [bool(d["persistence_error"]) for d in diagnostics] == [True, True, False]
        assert all(d["result"] == "success" and d["consecutive_failures"] == 0 for d in diagnostics)
        assert not scheduler._tasks["failing"].done()
        assert healthy.calls >= 2 and "fixture-private-storage-details" not in caplog.text
        history = await storage.query_history("failing", "sample")
        assert [point["numeric_value"] for point in history[:3]] == [1, 2, 3]
    finally:
        await scheduler.stop()
        await hub.disconnect(viewer, "detail")
        await storage.close()


@pytest.mark.asyncio
async def test_agency_coverage_counts_configured_sites_before_their_first_poll(tmp_path: Path) -> None:
    agencies = [DummyPlugin(f"agency_{i}", f"Agency {i}", {"category": "agency"}) for i in range(8)]
    website = DummyPlugin("website", "Website", {"category": "website"})
    scheduler = MonitorScheduler([*agencies, website], AsyncStorage(tmp_path / "coverage.db"), WebSocketHub())

    initial = scheduler.compute_global_stats()
    assert (initial.agency_ok, initial.agency_configured_total) == (0, 8)
    assert initial.agency_total == 0

    statuses = [ModuleStatus.OK, ModuleStatus.WARN, ModuleStatus.AUTH_EXPIRED, ModuleStatus.ERROR, ModuleStatus.OK]
    for plugin, status in zip(agencies, statuses):
        state = scheduler.get_state(plugin.module_id)
        assert state is not None
        snapshot = ModuleSnapshot.model_validate(await plugin.poll())
        state.snapshot = snapshot.model_copy(update={"status": status})
    stale = scheduler.get_state(agencies[4].module_id)
    assert stale is not None and stale.snapshot is not None
    stale.snapshot = stale.snapshot.model_copy(
        update={"updated_at": int(time.time()) - 2 * stale.snapshot.poll_interval_sec - 1}
    )

    after_poll = scheduler.compute_global_stats()
    assert (after_poll.agency_ok, after_poll.agency_configured_total) == (1, 8)
    assert after_poll.agency_total == 5
    assert scheduler.get_snapshots()[-1].status == ModuleStatus.STALE


@pytest.mark.asyncio
async def test_scheduler_isolates_timeout_and_backoff_without_blocking_others(tmp_path: Path) -> None:
    storage = AsyncStorage(tmp_path / "test.db")
    await storage.init()
    ws_hub = WebSocketHub()

    p_timeout = DummyPlugin(
        "p_timeout",
        "Timeout Node",
        {"category": "server", "poll_interval_sec": 1, "timeout_sec": 0.1, "mode": "timeout"},
    )
    p_err = DummyPlugin(
        "p_err",
        "Error Node",
        {"category": "website", "poll_interval_sec": 1, "timeout_sec": 1, "mode": "error"},
    )
    p_ok = DummyPlugin(
        "p_ok",
        "Healthy Node",
        {"category": "agency", "poll_interval_sec": 0.08, "timeout_sec": 1, "mode": "ok"},
    )
    p_ok.poll_interval_sec = 0.08  # type: ignore[assignment]
    p_timeout.timeout_sec = 0.08  # type: ignore[assignment]

    scheduler = MonitorScheduler(
        plugins=[p_timeout, p_err, p_ok],
        storage=storage,
        ws_hub=ws_hub,
        base_backoff_sec=0.05,
        max_backoff_sec=0.2,
    )
    await scheduler.start()
    try:
        await asyncio.sleep(0.55)
        # p_ok 不应被 p_timeout 或 p_err 阻塞，应已完成多次轮询
        assert p_ok.calls >= 4
        # p_err 应触发指数退避且记录 ERROR 状态
        err_state = scheduler.get_state("p_err")
        assert err_state is not None
        assert err_state.fail_count >= 2
        assert err_state.snapshot is not None
        assert err_state.snapshot.status == ModuleStatus.ERROR
        # 验证指数退避间隔递增（至少第2次间隔 >= 第1次间隔）
        if len(p_err.call_times) >= 3:
            d1 = p_err.call_times[1] - p_err.call_times[0]
            d2 = p_err.call_times[2] - p_err.call_times[1]
            assert d2 >= d1 * 1.4
    finally:
        await scheduler.stop()
        await storage.close()


@pytest.mark.asyncio
async def test_scheduler_suspends_on_auth_expired_and_resumes_on_action(tmp_path: Path) -> None:
    storage = AsyncStorage(tmp_path / "auth.db")
    await storage.init()
    ws_hub = WebSocketHub()

    p_auth = DummyPlugin(
        "p_auth",
        "Agency Auth",
        {"category": "agency", "poll_interval_sec": 1, "timeout_sec": 1, "mode": "auth_expired"},
    )
    p_auth.poll_interval_sec = 0.05  # type: ignore[assignment]

    scheduler = MonitorScheduler(plugins=[p_auth], storage=storage, ws_hub=ws_hub)
    await scheduler.start()
    try:
        await asyncio.sleep(0.25)
        # 返回 auth_expired 后应立刻挂起，poll 只被调用 1 次，不会继续轮询
        assert p_auth.calls == 1
        state = scheduler.get_state("p_auth")
        assert state is not None
        assert state.suspended is True
        assert state.snapshot is not None
        assert state.snapshot.status == ModuleStatus.AUTH_EXPIRED

        # 执行恢复动作后，解除挂起并恢复正常轮询
        res = await scheduler.execute_action("p_auth", "recover", {})
        assert res["ok"] is True
        await asyncio.sleep(0.2)
        assert p_auth.calls >= 3
        assert state.suspended is False
        assert state.snapshot.status == ModuleStatus.OK
    finally:
        await scheduler.stop()
        await storage.close()
