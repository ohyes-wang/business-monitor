from __future__ import annotations

import asyncio
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from backend.core.config import AlertingConfig, AppConfig
from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.schema import MetricItem, ModuleDetail, ModuleSnapshot, ModuleSummary
from backend.core.secret_store import InMemoryMasterKeyProvider, SecretStore
from backend.core.storage import AsyncStorage
from backend.main import create_app


_MODULE = "collection_diagnostics_fixture"
_TOKEN = "fixture-collection-diagnostics-local-token"
_HEADERS = {"X-Local-Token": _TOKEN}
_SECRET = "fixture-private-secret-7945"
_MASTER_KEY = Fernet.generate_key()
_INTERVAL = 1200


@dataclass
class _Reading:
    status: str = "ok"
    timestamp: int = field(default_factory=lambda: int(time.time()))
    followups: int = 0
    failing_site: bool = False
    message: str | None = None
    fingerprint: str | None = None
    failure: str | None = None


class _Plugin(BaseMonitorPlugin):
    plugin_type = "collection_diagnostics_fixture"

    async def poll(self) -> dict[str, Any]:
        reading: _Reading = self.config["reading"]
        if reading.failure == "exception":
            raise RuntimeError(_SECRET)
        if reading.failure == "timeout":
            await asyncio.Event().wait()

        category = self.config["category"]
        metrics = [MetricItem(key="urgent_followups", label="急需回访", value=str(reading.followups), numeric_value=reading.followups)]
        if category == "server":
            metrics = [MetricItem(key="cpu", label="CPU 使用率", value="32%", numeric_value=32)]
            if reading.failing_site:
                metrics.append(MetricItem(key="site_jy_result", label="JY", value="上游超时", status="warn", numeric_value=0))
        level = "error" if reading.status == "auth_expired" else reading.status
        return ModuleSnapshot(
            module_id=self.module_id, name=self.name, category=category,
            status=reading.status, updated_at=reading.timestamp, poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="状态", badge_value=reading.status, alert_level=level,
                alert_msg=reading.message, alert_fingerprint=reading.fingerprint,
            ),
            detail=ModuleDetail(metrics=metrics),
        ).model_dump(mode="json")


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reading: _Reading, *, category: str = "agency") -> FastAPI:
    monkeypatch.setattr(
        "backend.core.plugin_loader._discover_plugins",
        lambda _: ({_Plugin.plugin_type: _Plugin}, {}, []),
    )
    config = AppConfig(
        base_dir=tmp_path, alerting=AlertingConfig(desktop_notify=False),
        modules=[{
            "module_id": _MODULE, "name": "采集诊断测试", "type": _Plugin.plugin_type, "category": category,
            "enabled": True, "poll_interval_sec": _INTERVAL, "timeout_sec": 1, "reading": reading,
        }],
    )
    store = SecretStore(tmp_path / "secrets.enc", key_provider=InMemoryMasterKeyProvider(_MASTER_KEY))
    store.set_secret(_MODULE, "token", _SECRET)
    return create_app(config=config, local_token=_TOKEN, secret_store=store)


def _module(client: TestClient, view: str = "detail") -> dict[str, Any]:
    response = client.get("/api/v1/snapshot", params={"view": view}, headers=_HEADERS)
    assert response.status_code == 200
    (module,) = response.json()["modules"]
    assert module["module_id"] == _MODULE
    return module


def _force_poll(client: TestClient) -> None:
    response = client.post(
        f"/api/v1/modules/{_MODULE}/action", headers=_HEADERS,
        json={"action_id": "force_poll", "payload": {}},
    )
    assert response.status_code == 200 and response.json()["ok"]


def _diagnostics(client: TestClient) -> dict[str, Any]:
    return _module(client)["detail"]["collection"]


def _updates(socket: WebSocketTestSession) -> list[dict[str, Any]]:
    socket.send_text("ping")
    messages = []
    for _ in range(8):
        message = socket.receive_json()
        if message["type"] == "pong":
            return messages
        messages.append(message)
    pytest.fail("WebSocket ping did not delimit the snapshot updates")


def test_business_warning_keeps_success_and_only_detail_gets_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _Reading(followups=2)
    app = _app(tmp_path, monkeypatch, reading)
    with TestClient(app) as client:
        _force_poll(client)
        first = _diagnostics(client)
        assert first["result"] == "business_warning" and "回访" in first["reason"]
        assert first["last_attempt_at"] > 0 and first["last_success_at"] > 0
        assert first["next_poll_at"] > first["last_attempt_at"]
        state = app.state.scheduler.get_state(_MODULE)
        assert state is not None and state.next_poll_at is not None
        assert abs((first["next_poll_at"] - time.time()) - (state.next_poll_at - time.monotonic())) < 1
        assert first["duration_ms"] >= 0
        assert not first["paused"] and not first["in_progress"]
        assert "detail" not in _module(client, "summary")

        with (
            client.websocket_connect(f"/ws?channel=detail&token={_TOKEN}") as detail,
            client.websocket_connect(f"/ws?channel=summary&token={_TOKEN}") as summary,
        ):
            initial = detail.receive_json()
            assert "collection_id" not in initial
            first_poll = initial["modules"][0]["detail"]["collection"]
            assert first_poll["result"] == "business_warning"
            summary_initial = summary.receive_json()
            assert "detail" not in summary_initial["modules"][0]
            assert "active_collections" not in summary_initial
            reading.followups = 0
            _force_poll(client)
            started, detail_update = _updates(detail)
            (summary_update,) = _updates(summary)
            diagnosed = detail_update["module"]["detail"]["collection"]
            assert started == {
                "type": "collection_started",
                "module_id": _MODULE,
                "collection_id": detail_update["collection_id"],
                "attempted_at": diagnosed["last_attempt_at"],
            }
            assert detail_update["collection_id"] == diagnosed["collection_id"]
            assert int(diagnosed["collection_id"]) > int(first_poll["collection_id"])
            assert "collection_id" not in summary_update
            assert detail_update["module"]["status"] == "ok"
            assert diagnosed["result"] == "success" and diagnosed["reason"] is None
            assert diagnosed["last_success_at"] >= first["last_success_at"]
            assert diagnosed["next_poll_at"] > diagnosed["last_attempt_at"]
            assert "detail" not in summary_update["module"]


def test_failed_attempt_does_not_replace_previous_success_and_redacts_failure_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _Reading()
    with TestClient(_app(tmp_path, monkeypatch, reading)) as client:
        _force_poll(client)
        success_at = _diagnostics(client)["last_success_at"]

        reading.status = "error"
        reading.timestamp += 10
        reading.message = f"采集接口不可用 {_SECRET}"
        _force_poll(client)
        explicit = _diagnostics(client)
        assert explicit["result"] == "collection_failed"
        assert explicit["consecutive_failures"] == 1
        assert explicit["last_success_at"] == success_at
        assert "采集接口不可用" in explicit["reason"] and _SECRET not in explicit["reason"]

        reading.failure = "exception"
        _force_poll(client)
        thrown = _diagnostics(client)
        assert thrown["consecutive_failures"] == 2
        assert thrown["result"] == "collection_failed" and thrown["last_success_at"] == success_at
        assert "采集异常" in thrown["reason"] and _SECRET not in thrown["reason"]
        assert thrown["next_poll_at"] > thrown["last_attempt_at"]

        reading.failure = "timeout"
        _force_poll(client)
        timed_out = _diagnostics(client)
        assert timed_out["consecutive_failures"] == 3
        assert timed_out["result"] == "collection_failed" and timed_out["last_success_at"] == success_at
        assert "超时" in timed_out["reason"] and timed_out["duration_ms"] >= 800
        assert timed_out["next_poll_at"] > timed_out["last_attempt_at"]

        reading.status = "ok"
        reading.failure = None
        reading.followups = 1
        _force_poll(client)
        assert _diagnostics(client)["result"] == "business_warning"
        assert _diagnostics(client)["consecutive_failures"] == 0


def test_auth_expiry_pauses_next_poll_and_keeps_verified_success_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _Reading()
    with TestClient(_app(tmp_path, monkeypatch, reading)) as client:
        _force_poll(client)
        success_at = _diagnostics(client)["last_success_at"]
        history_url = f"/api/v1/history/{_MODULE}?metric_key=urgent_followups"
        prior_history = client.get(history_url, headers=_HEADERS).json()["points"]
        assert prior_history
        reading.status = "auth_expired"
        reading.message = "登录态已失效"
        reading.timestamp += 10
        _force_poll(client)
        auth = _diagnostics(client)
        assert auth["result"] == "auth_expired" and "失效" in auth["reason"]
        assert auth["paused"] and auth["next_poll_at"] is None
        assert auth["last_success_at"] == success_at

    with TestClient(_app(tmp_path, monkeypatch, reading)) as restarted:
        restored = _diagnostics(restarted)
        assert restored["result"] == "auth_expired" and restored["paused"]
        assert restored["next_poll_at"] is None and restored["last_success_at"] == success_at
        assert restarted.get(history_url, headers=_HEADERS).json()["points"] == prior_history


def test_resource_warning_partial_site_failure_and_stale_data_are_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _Reading(status="warn", fingerprint="resource_warn", message="CPU 偏高")
    with TestClient(_app(tmp_path, monkeypatch, reading, category="server")) as client:
        _force_poll(client)
        warned = _diagnostics(client)
        assert warned["result"] == "check_warning" and warned["last_success_at"] > 0

        reading.failing_site = True
        reading.fingerprint = "site_jy_failed"
        reading.message = "JY 检查失败（上游超时）"
        _force_poll(client)
        partial = _diagnostics(client)
        assert partial["result"] == "partial_failure" and "JY" in partial["reason"]

        reading.status = "ok"
        reading.failing_site = False
        reading.timestamp = int(time.time()) - 2 * _INTERVAL - 10
        reading.message = None
        _force_poll(client)
        module = _module(client)
        stale = module["detail"]["collection"]
        assert module["status"] == "stale" and stale["result"] == "stale"
        assert stale["stale_after_at"] <= stale["last_attempt_at"]
        assert "未更新" in stale["reason"] or "陈旧" in stale["reason"]


@pytest.mark.parametrize("operation", ["read", "write"])
def test_diagnostics_storage_failure_does_not_stop_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    reading = _Reading()
    if operation == "read":
        get_kv = AsyncStorage.get_kv

        async def fail_diagnostics_read(store: AsyncStorage, key: str) -> str | None:
            if key == f"collection:{_MODULE}":
                raise sqlite3.OperationalError("fixture diagnostics storage unavailable")
            return await get_kv(store, key)

        monkeypatch.setattr(AsyncStorage, "get_kv", fail_diagnostics_read)
    else:
        set_kv = AsyncStorage.set_kv

        async def fail_diagnostics_write(store: AsyncStorage, key: str, value: str) -> None:
            if key == f"collection:{_MODULE}":
                raise sqlite3.OperationalError("fixture diagnostics storage unavailable")
            await set_kv(store, key, value)

        monkeypatch.setattr(AsyncStorage, "set_kv", fail_diagnostics_write)

    with TestClient(_app(tmp_path, monkeypatch, reading)) as client:
        _force_poll(client)
        reading.followups = 2
        _force_poll(client)
        snapshot = _module(client)
        assert snapshot["status"] == "warn"
        assert snapshot["detail"]["collection"]["result"] == "business_warning"
        assert snapshot["detail"]["collection"]["next_poll_at"] > time.time()
