from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from backend.core.config import AlertingConfig, AppConfig
from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.schema import MetricItem, ModuleDetail, ModuleSnapshot, ModuleSummary
from backend.core.secret_store import InMemoryMasterKeyProvider, SecretStore
from backend.main import create_app


_MODULE_ID = "agency_fixture"
_TOKEN = "fixture-local-token"
_HEADERS = {"X-Local-Token": _TOKEN}
_ACTION_URL = f"/api/v1/modules/{_MODULE_ID}/action"


class _AgencyFixture(BaseMonitorPlugin):
    plugin_type = "dismissal_fixture"

    async def poll(self) -> dict[str, Any]:
        status = self.config["fixture_status"]
        metrics = [
            MetricItem(key=key, label=key, value=str(value), numeric_value=value)
            for key, value in self.config["fixture_counts"].items()
        ]
        return ModuleSnapshot(
            module_id=self.module_id,
            category="agency",
            name=self.name,
            status=status,
            updated_at=int(time.time()),
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(badge_label="采集", badge_value=status),
            detail=ModuleDetail(metrics=metrics),
        ).model_dump(mode="json")


@pytest.fixture
def counts() -> dict[str, int]:
    return {"account_expiring_7d": 3, "urgent_followups": 0}


def _app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: dict[str, int], *, status: str = "ok",
) -> FastAPI:
    monkeypatch.setattr(
        "backend.core.plugin_loader._discover_plugins",
        lambda _: ({_AgencyFixture.plugin_type: _AgencyFixture}, {}, []),
    )
    config = AppConfig(
        base_dir=tmp_path,
        alerting=AlertingConfig(cooldown_sec=0, desktop_notify=True),
        modules=[{
            "module_id": _MODULE_ID,
            "name": "代理测试站",
            "type": _AgencyFixture.plugin_type,
            "category": "agency",
            "poll_interval_sec": 3600,
            "fixture_counts": counts,
            "fixture_status": status,
        }],
    )
    secrets = SecretStore(tmp_path / "secrets.enc", key_provider=InMemoryMasterKeyProvider())
    return create_app(config=config, local_token=_TOKEN, secret_store=secrets)


def _action(client: TestClient, action_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    response = client.post(_ACTION_URL, headers=_HEADERS, json={"action_id": action_id, "payload": payload or {}})
    assert response.status_code == 200
    return response.json()


def _snapshot(client: TestClient, view: str = "detail") -> tuple[dict[str, Any], dict[str, Any]]:
    response = client.get("/api/v1/snapshot", params={"view": view}, headers=_HEADERS)
    assert response.status_code == 200
    body = response.json()
    (module,) = body["modules"]
    return module, body["global_stats"]


def _pending_ws_messages(socket: WebSocketTestSession) -> list[dict[str, Any]]:
    socket.send_text("ping")
    messages = []
    for _ in range(8):
        message = socket.receive_json()
        if message["type"] == "pong":
            return messages
        messages.append(message)
    pytest.fail("WebSocket ping did not delimit the pending snapshot notifications")


def test_dismiss_stays_closed_on_poll_while_status_and_alert_history_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: dict[str, int],
) -> None:
    with TestClient(_app(tmp_path, monkeypatch, counts)) as client:
        assert _action(client, "force_poll")["ok"]
        before, _ = _snapshot(client)
        key = before["summary"]["alert_key"]
        assert key and before["summary"]["alert_dismissed"] is False

        unauthorized = client.post(_ACTION_URL, json={"action_id": "dismiss_alert", "payload": {"key": key}})
        assert unauthorized.status_code == 401
        original_alerts = client.get("/api/v1/alerts", headers=_HEADERS).json()["alerts"]
        (original_id, *_) = [alert["id"] for alert in original_alerts if alert["fingerprint"] == "expiring_soon"]

        with client.websocket_connect(f"/ws?channel=summary&token={_TOKEN}") as socket:
            assert socket.receive_json()["type"] == "initial_snapshot"
            assert _action(client, "dismiss_alert", {"key": key})["ok"]
            (dismissed_update,) = _pending_ws_messages(socket)
            assert dismissed_update["type"] == "snapshot_update"
            assert dismissed_update["module"]["summary"]["alert_dismissed"] is True

            counts["account_expiring_7d"] = 5
            assert _action(client, "force_poll")["ok"]
            (poll_update,) = _pending_ws_messages(socket)
            assert poll_update["type"] == "snapshot_update"
            assert poll_update["module"]["summary"]["alert_key"] == key
            assert poll_update["module"]["summary"]["alert_dismissed"] is True
            assert poll_update["module"]["status"] == "warn"
            assert poll_update["global_stats"]["expiring_soon_total"] == 5

        after, stats = _snapshot(client, view="summary")
        assert after["summary"]["alert_dismissed"] is True
        assert "5 个" in after["summary"]["alert_msg"]
        assert stats["alert_count"] == 1
        latest_alerts = client.get("/api/v1/alerts", headers=_HEADERS).json()["alerts"]
        assert any(alert["id"] == original_id for alert in latest_alerts)
        assert any(alert["fingerprint"] == "expiring_soon" and "5 个" in alert["message"] for alert in latest_alerts)


def test_changed_condition_and_recovery_make_next_warning_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: dict[str, int],
) -> None:
    with TestClient(_app(tmp_path, monkeypatch, counts)) as client:
        assert _action(client, "force_poll")["ok"]
        initial, _ = _snapshot(client)
        initial_key = initial["summary"]["alert_key"]
        assert _action(client, "dismiss_alert", {"key": initial_key})["ok"]

        counts["urgent_followups"] = 2
        assert _action(client, "force_poll")["ok"]
        changed, _ = _snapshot(client)
        assert changed["summary"]["alert_fingerprint"] == initial["summary"]["alert_fingerprint"]
        changed_key = changed["summary"]["alert_key"]
        assert changed_key and changed_key != initial_key
        assert changed["summary"]["alert_dismissed"] is False
        assert _action(client, "dismiss_alert", {"key": initial_key})["ok"] is False
        assert _action(client, "dismiss_alert", {"key": changed_key})["ok"]

        counts.update(account_expiring_7d=0, urgent_followups=0)
        assert _action(client, "force_poll")["ok"]
        recovered, _ = _snapshot(client)
        assert recovered["status"] == "ok"
        assert recovered["summary"]["alert_key"] is None
        assert recovered["summary"]["alert_dismissed"] is False

        counts.update(account_expiring_7d=3, urgent_followups=2)
        assert _action(client, "force_poll")["ok"]
        recurred, _ = _snapshot(client)
        assert recurred["status"] == "warn"
        assert recurred["summary"]["alert_dismissed"] is False


def test_dismissal_survives_backend_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: dict[str, int],
) -> None:
    with TestClient(_app(tmp_path, monkeypatch, counts)) as client:
        assert _action(client, "force_poll")["ok"]
        before, _ = _snapshot(client)
        key = before["summary"]["alert_key"]
        assert key
        assert _action(client, "dismiss_alert", {"key": key})["ok"]

    counts["account_expiring_7d"] = 7
    with TestClient(_app(tmp_path, monkeypatch, counts)) as restarted:
        assert _action(restarted, "force_poll")["ok"]
        after, stats = _snapshot(restarted, view="summary")
        assert after["status"] == "warn"
        assert after["summary"]["alert_key"] == key
        assert after["summary"]["alert_dismissed"] is True
        assert stats["expiring_soon_total"] == 7


def test_dismissed_expired_credentials_remain_suspended_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: dict[str, int],
) -> None:
    with TestClient(_app(tmp_path, monkeypatch, counts, status="auth_expired")) as client:
        _action(client, "force_poll")
        expired, _ = _snapshot(client)
        assert expired["status"] == "auth_expired"
        key = expired["summary"]["alert_key"]
        assert key
        assert _action(client, "dismiss_alert", {"key": key})["ok"]

    with TestClient(_app(tmp_path, monkeypatch, counts)) as restarted:
        assert _action(restarted, "force_poll")["ok"] is False
        expired, stats = _snapshot(restarted)
        assert expired["status"] == "auth_expired"
        assert expired["summary"]["alert_key"] == key
        assert expired["summary"]["alert_dismissed"] is True
        assert stats["auth_expired_count"] == 1
