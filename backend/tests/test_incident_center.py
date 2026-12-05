from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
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


_TOKEN = "fixture-incident-api-token"
_HEADERS = {"X-Local-Token": _TOKEN}
_AGENCY_ID = "agency_incident_fixture"
_SERVER_ID = "server_incident_fixture"


@dataclass
class _Reading:
    observed_at: int = field(default_factory=lambda: int(time.time()) - 60)
    status: str = "ok"
    expiry: int = 0
    followups: int = 0
    fingerprint: str | None = None
    message: str | None = None
    raw_error: str | None = None
    sites: dict[str, bool] = field(default_factory=dict)
    pending: bool = False
    poll_error: bool = False


class _FixturePlugin(BaseMonitorPlugin):
    plugin_type = "incident_fixture"

    async def poll(self) -> dict[str, Any]:
        reading: _Reading = self.config["reading"]
        if reading.pending:
            await asyncio.Event().wait()
        if reading.poll_error:
            raise ConnectionError("测试采集异常")

        if self.config["category"] == "server":
            metrics = [
                MetricItem(
                    key="ssh_status", label="SSH 采集状态",
                    status="error" if reading.status == "error" else "ok",
                    value="采集失败" if reading.status == "error" else "已连接",
                ),
            ]
            for site, fails in reading.sites.items():
                code = 504 if fails else 200
                status = "warn" if fails else "ok"
                metrics.extend([
                    MetricItem(key=f"site_{site}_url", label=f"{site.upper()} 地址", value=f"https://{site}.invalid/"),
                    MetricItem(
                        key=f"site_{site}_result", label=f"{site.upper()} 访问状态", status=status,
                        value="上游超时" if fails else "可访问", numeric_value=0 if fails else 1,
                    ),
                    MetricItem(
                        key=f"site_{site}_http_status", label=f"{site.upper()} HTTP 状态",
                        value=f"HTTP {code}", numeric_value=code, status=status,
                    ),
                ])
        else:
            metrics = [
                MetricItem(key=key, label=key, value=str(value), numeric_value=value)
                for key, value in {
                    "account_expiring_7d": reading.expiry,
                    "urgent_followups": reading.followups,
                }.items()
            ]

        severity = reading.status if reading.status in {"ok", "warn"} else "error"
        return ModuleSnapshot(
            module_id=self.module_id,
            category=self.config["category"],
            name=self.name,
            status=reading.status,
            updated_at=reading.observed_at,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="采集", badge_value=reading.status, alert_level=severity,
                alert_fingerprint=reading.fingerprint, alert_msg=reading.message,
            ),
            detail=ModuleDetail(metrics=metrics, raw_error=reading.raw_error),
        ).model_dump(mode="json")


def _module(module_id: str, reading: _Reading, *, category: str = "agency", enabled: bool = True) -> dict[str, Any]:
    return {
        "module_id": module_id,
        "type": _FixturePlugin.plugin_type,
        "category": category,
        "name": module_id,
        "poll_interval_sec": 3600,
        "enabled": enabled,
        "reading": reading,
    }


def _app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *modules: dict[str, Any], secret: str | None = None,
) -> FastAPI:
    monkeypatch.setattr(
        "backend.core.plugin_loader._discover_plugins",
        lambda _: ({_FixturePlugin.plugin_type: _FixturePlugin}, {}, []),
    )
    config = AppConfig(
        base_dir=tmp_path,
        alerting=AlertingConfig(cooldown_sec=3600, desktop_notify=False),
        modules=list(modules),
    )
    secrets = SecretStore(tmp_path / "secrets.enc", key_provider=InMemoryMasterKeyProvider())
    if secret is not None:
        secrets.set_secret(_AGENCY_ID, "token", secret)
    return create_app(config=config, local_token=_TOKEN, secret_store=secrets)


def _action(
    client: TestClient, module_id: str, action_id: str = "force_poll", payload: dict[str, Any] | None = None,
) -> bool:
    response = client.post(
        f"/api/v1/modules/{module_id}/action", headers=_HEADERS,
        json={"action_id": action_id, "payload": payload or {}},
    )
    assert response.status_code == 200
    return response.json()["ok"]


def _incidents(client: TestClient) -> list[dict[str, Any]]:
    response = client.get("/api/v1/incidents", headers=_HEADERS)
    assert response.status_code == 200
    return response.json()["incidents"]


def _snapshot(client: TestClient, view: str = "detail") -> dict[str, Any]:
    response = client.get("/api/v1/snapshot", params={"view": view}, headers=_HEADERS)
    assert response.status_code == 200
    return response.json()


def _dismiss(client: TestClient, module_id: str) -> None:
    module = next(module for module in _snapshot(client)["modules"] if module["module_id"] == module_id)
    key = module["summary"]["alert_key"]
    assert key
    assert _action(client, module_id, "dismiss_alert", {"key": key})


def _updates(socket: WebSocketTestSession) -> list[dict[str, Any]]:
    socket.send_text("ping")
    messages = []
    for _ in range(8):
        message = socket.receive_json()
        if message["type"] == "pong":
            return messages
        messages.append(message)
    pytest.fail("WebSocket ping did not delimit the pending snapshot updates")


def test_repeat_observations_merge_without_waiting_for_alert_cooldown_and_only_publish_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _Reading(expiry=2)
    first_seen = reading.observed_at
    with TestClient(_app(tmp_path, monkeypatch, _module(_AGENCY_ID, reading))) as client:
        assert client.get("/api/v1/incidents").status_code == 401
        assert _action(client, _AGENCY_ID)
        (before,) = _incidents(client)
        assert before["fingerprint"] == "expiring_soon"
        assert before["level"] == "warn"
        assert before["first_seen_at"] == before["last_seen_at"] == first_seen
        assert before["resolved_at"] is None
        assert before["dismissed_at"] is None

        with (
            client.websocket_connect(f"/ws?channel=detail&token={_TOKEN}") as detail,
            client.websocket_connect(f"/ws?channel=summary&token={_TOKEN}") as summary,
        ):
            assert detail.receive_json()["type"] == "initial_snapshot"
            summary_initial = summary.receive_json()
            assert summary_initial["type"] == "initial_snapshot"
            assert "incidents" not in summary_initial

            reading.expiry = 5
            assert _action(client, _AGENCY_ID)
            started, detail_update = _updates(detail)
            (summary_update,) = _updates(summary)
            (same_second,) = detail_update["incidents"]
            assert started["type"] == "collection_started"
            assert started["collection_id"] == detail_update["collection_id"]
            assert detail_update["type"] == summary_update["type"] == "snapshot_update"
            assert "incidents" not in summary_update
            assert detail_update["incident_intervals_changed"] is False
            assert "incident_intervals_changed" not in summary_update
            assert same_second["id"] == before["id"]
            assert same_second["occurrences"] == before["occurrences"] + 1
            assert same_second["first_seen_at"] == same_second["last_seen_at"] == first_seen
            assert "5" in same_second["message"]

        reading.observed_at += 12
        assert _action(client, _AGENCY_ID)
        (latest,) = _incidents(client)
        assert latest["id"] == before["id"]
        assert latest["first_seen_at"] == first_seen
        assert latest["last_seen_at"] == reading.observed_at
        assert latest["occurrences"] == before["occurrences"] + 2

        response = client.get("/api/v1/alerts", headers=_HEADERS)
        assert response.status_code == 200
        (only_alert,) = [alert for alert in response.json()["alerts"] if alert["fingerprint"] == "expiring_soon"]
        assert only_alert["created_at"] == first_seen


def test_dismissed_incident_survives_restart_and_recurrence_creates_a_new_episode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _Reading(expiry=4)
    with TestClient(_app(tmp_path, monkeypatch, _module(_AGENCY_ID, reading))) as client:
        assert _action(client, _AGENCY_ID)
        (before,) = _incidents(client)
        with client.websocket_connect(f"/ws?channel=detail&token={_TOKEN}") as detail:
            assert detail.receive_json()["type"] == "initial_snapshot"
            _dismiss(client, _AGENCY_ID)
            (update,) = _updates(detail)
            assert update["type"] == "snapshot_update"
            assert update["module"]["summary"]["alert_dismissed"] is True
            (incident_update,) = update["incidents"]
        (dismissed,) = _incidents(client)
        assert incident_update == dismissed
        assert dismissed["id"] == before["id"]
        assert dismissed["dismissed_at"] is not None
        assert dismissed["occurrences"] == before["occurrences"]

        reading.observed_at += 10
        assert _action(client, _AGENCY_ID)
        (ongoing,) = _incidents(client)
        assert ongoing["dismissed_at"] == dismissed["dismissed_at"]
        assert ongoing["occurrences"] == dismissed["occurrences"] + 1

    with TestClient(_app(tmp_path, monkeypatch, _module(_AGENCY_ID, reading))) as restarted:
        reading.observed_at += 10
        assert _action(restarted, _AGENCY_ID)
        (persisted,) = _incidents(restarted)
        assert persisted["id"] == before["id"]
        assert persisted["first_seen_at"] == before["first_seen_at"]
        assert persisted["last_seen_at"] == reading.observed_at
        assert persisted["occurrences"] > ongoing["occurrences"]
        assert persisted["dismissed_at"] == dismissed["dismissed_at"]

        reading.observed_at += 10
        reading.expiry = 0
        assert _action(restarted, _AGENCY_ID)
        (recovered,) = _incidents(restarted)
        assert recovered["id"] == before["id"]
        assert recovered["resolved_at"] is not None
        assert recovered["resolved_at"] >= persisted["last_seen_at"]
        assert recovered["last_seen_at"] == persisted["last_seen_at"]

        reading.observed_at += 10
        reading.expiry = 7
        assert _action(restarted, _AGENCY_ID)
        active, history = _incidents(restarted)
        assert active["id"] != before["id"]
        assert active["fingerprint"] == history["fingerprint"] == "expiring_soon"
        assert active["resolved_at"] is None
        assert active["dismissed_at"] is None
        assert active["first_seen_at"] == active["last_seen_at"] == reading.observed_at
        assert active["occurrences"] == 1
        assert history == recovered


def test_clear_hides_active_and_recovered_records_without_removing_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _Reading(expiry=4, followups=3)
    visible_url = "/api/v1/incidents?visible_only=true"
    clear_url = "/api/v1/incidents/clear"
    with TestClient(_app(tmp_path, monkeypatch, _module(_AGENCY_ID, reading))) as client:
        assert _action(client, _AGENCY_ID)
        reading.followups = 0
        reading.observed_at += 5
        assert _action(client, _AGENCY_ID)
        active, recovered = _incidents(client)
        assert active["resolved_at"] is None and recovered["resolved_at"] is not None
        cutoff = max(active["id"], recovered["id"])
        assert client.get(visible_url, headers=_HEADERS).json() == {
            "incidents": [active, recovered], "cleared_through_id": 0,
        }
        timeline_url = f"/api/v1/incidents/{_AGENCY_ID}/timeline"
        before_intervals = client.get(timeline_url, headers=_HEADERS).json()["intervals"]
        before_alerts = client.get("/api/v1/alerts", headers=_HEADERS).json()["alerts"]
        assert client.post(clear_url).status_code == 401

        with (
            client.websocket_connect(f"/ws?channel=detail&token={_TOKEN}") as detail,
            client.websocket_connect(f"/ws?channel=summary&token={_TOKEN}") as summary,
        ):
            assert detail.receive_json()["type"] == summary.receive_json()["type"] == "initial_snapshot"
            assert client.post(clear_url, headers=_HEADERS).json() == {"cleared_through_id": cutoff}
            assert _updates(detail) == [{"type": "incidents_cleared", "cleared_through_id": cutoff}]
            assert _updates(summary) == []

        assert client.get(visible_url, headers=_HEADERS).json() == {
            "incidents": [], "cleared_through_id": cutoff,
        }
        assert _incidents(client) == [active, recovered]
        assert client.get("/api/v1/alerts", headers=_HEADERS).json()["alerts"] == before_alerts
        assert client.get(timeline_url, headers=_HEADERS).json()["intervals"] == before_intervals
        assert client.post(clear_url, headers=_HEADERS).json() == {"cleared_through_id": cutoff}

        reading.expiry = 5
        reading.observed_at += 5
        assert _action(client, _AGENCY_ID)
        repeat, _ = _incidents(client)
        assert (repeat["id"], repeat["occurrences"]) == (active["id"], active["occurrences"] + 1)
        assert not client.get(visible_url, headers=_HEADERS).json()["incidents"]

    with TestClient(_app(tmp_path, monkeypatch, _module(_AGENCY_ID, reading))) as restarted:
        assert restarted.get(visible_url, headers=_HEADERS).json() == {
            "incidents": [], "cleared_through_id": cutoff,
        }
        reading.expiry = 0
        reading.observed_at += 5
        assert _action(restarted, _AGENCY_ID)
        assert not restarted.get(visible_url, headers=_HEADERS).json()["incidents"]

        reading.expiry = 6
        reading.observed_at += 5
        assert _action(restarted, _AGENCY_ID)
        (new_incident,) = restarted.get(visible_url, headers=_HEADERS).json()["incidents"]
        assert new_incident["id"] > cutoff
        assert new_incident["fingerprint"] == active["fingerprint"]
        assert {item["id"] for item in _incidents(restarted)} == {active["id"], recovered["id"], new_incident["id"]}


def test_two_business_causes_and_two_site_probes_recover_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agency = _Reading(expiry=2, followups=3)
    server = _Reading(status="warn", fingerprint="site_cs_failed", sites={"cs": True, "jy": True})
    with TestClient(_app(
        tmp_path, monkeypatch, _module(_AGENCY_ID, agency), _module(_SERVER_ID, server, category="server"),
    )) as client:
        assert _action(client, _AGENCY_ID)
        assert _action(client, _SERVER_ID)
        initial = {row["fingerprint"]: row for row in _incidents(client)}
        assert set(initial) == {"expiring_soon", "need_visit", "site_cs_failed", "site_jy_failed"}
        assert all(row["resolved_at"] is None for row in initial.values())

        server.poll_error = True
        assert _action(client, _SERVER_ID)
        failed_poll = {row["fingerprint"]: row for row in _incidents(client)}
        assert failed_poll["poll_exception"]["resolved_at"] is None
        assert failed_poll["site_cs_failed"] == initial["site_cs_failed"]
        assert failed_poll["site_jy_failed"] == initial["site_jy_failed"]

        agency.followups = 0
        agency.observed_at += 10
        assert _action(client, _AGENCY_ID)
        server.poll_error = False
        server.sites["cs"] = False
        server.status = "error"
        server.fingerprint = "ssh_unreachable"
        server.message = "SSH 探针不可达"
        server.observed_at += 10
        assert _action(client, _SERVER_ID)

        latest = {row["fingerprint"]: row for row in _incidents(client)}
        for fingerprint in ("need_visit", "site_cs_failed"):
            assert latest[fingerprint]["id"] == initial[fingerprint]["id"]
            assert latest[fingerprint]["resolved_at"] is not None
        for fingerprint in ("expiring_soon", "site_jy_failed"):
            assert latest[fingerprint]["id"] == initial[fingerprint]["id"]
            assert latest[fingerprint]["occurrences"] == initial[fingerprint]["occurrences"] + 1
            assert latest[fingerprint]["resolved_at"] is None
        assert latest["ssh_unreachable"]["level"] == "error"
        assert latest["ssh_unreachable"]["resolved_at"] is None
        timeline = client.get(f"/api/v1/incidents/{_SERVER_ID}/timeline", headers=_HEADERS).json()
        scopes = {item["incident"]["fingerprint"]: set(item["metric_keys"]) for item in timeline["intervals"]}
        assert scopes["site_jy_failed"] == {"site_jy_result", "site_jy_http_status", "site_jy_latency_ms"}
        assert scopes["site_cs_failed"] == {"site_cs_result", "site_cs_http_status", "site_cs_latency_ms"}
        assert not scopes["ssh_unreachable"]


def test_coverage_separates_successful_collection_and_business_normal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(_app(
        tmp_path,
        monkeypatch,
        _module("normal", _Reading()),
        _module("business_warn", _Reading(followups=3)),
        _module("stale", _Reading(observed_at=int(time.time()) - 7300)),
        _module("expired", _Reading(status="auth_expired")),
        _module("error", _Reading(status="error")),
        _module("pending", _Reading(pending=True)),
        _module("disabled", _Reading(), enabled=False),
    )) as client:
        for module_id in ("normal", "business_warn", "stale", "error"):
            assert _action(client, module_id)
        _action(client, "expired")

        data = _snapshot(client, view="summary")
        statuses = {module["module_id"]: module["status"] for module in data["modules"]}
        assert statuses == {
            "normal": "ok", "business_warn": "warn", "stale": "stale", "expired": "auth_expired", "error": "error",
        }
        stats = data["global_stats"]
        assert stats["agency_configured_total"] == 6
        assert stats["agency_collected_ok"] == 2
        assert stats["agency_ok"] == 1


def test_incident_api_does_not_expose_credentials_or_raw_error_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    known_secret = "sample-local-stored-secret_9h7f"
    bearer = "sample-unlisted-bearer_4dp9"
    raw_detail = "sample-private-raw-detail_3cg6"
    reading = _Reading(
        status="error", fingerprint="poll_auth_error",
        message=f"请求失败 {known_secret} Authorization: Bearer {bearer}",
        raw_error=raw_detail,
    )
    with TestClient(_app(tmp_path, monkeypatch, _module(_AGENCY_ID, reading), secret=known_secret)) as client:
        assert _action(client, _AGENCY_ID)
        response = client.get("/api/v1/incidents?limit=1", headers=_HEADERS)
        assert response.status_code == 200
        (incident,) = response.json()["incidents"]
        assert incident["module_id"] == _AGENCY_ID
        assert incident["level"] == "error"
        assert known_secret not in response.text
        assert bearer not in response.text
        assert raw_detail not in response.text
        timeline = client.get(f"/api/v1/incidents/{_AGENCY_ID}/timeline?hours=720", headers=_HEADERS)
        assert timeline.status_code == 200
        data = timeline.json()
        assert data["end_at"] - data["start_at"] == 720 * 3600
        assert data["intervals"][0]["incident"] == incident
        assert data["intervals"][0]["metric_keys"] == []
        assert all(secret not in timeline.text for secret in (known_secret, bearer, raw_detail))
        assert client.get(f"/api/v1/incidents/{_AGENCY_ID}/timeline").status_code == 401
