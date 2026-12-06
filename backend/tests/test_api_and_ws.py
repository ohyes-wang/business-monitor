from __future__ import annotations

import logging
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.core.config import DEFAULT_MODULES_CONFIG, AppConfig
from backend.main import create_app


def _make_test_app(tmp_path: Path, token: str = "test-secret-token"):
    cfg = AppConfig(base_dir=tmp_path, modules=deepcopy(DEFAULT_MODULES_CONFIG["modules"]))
    return create_app(config=cfg, local_token=token, base_backoff_sec=0.05, max_backoff_sec=0.2)


def _receive_type(ws, message_type: str, *, module_id: str | None = None):
    for _ in range(10):
        message = ws.receive_json()
        if message["type"] == message_type and (module_id is None or message["module"]["module_id"] == module_id):
            return message
    pytest.fail(f"未收到 {message_type} 消息")


def test_token_auth_and_snapshot_views(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    headers = {"X-Local-Token": "test-secret-token"}

    with TestClient(app) as client:
        # 健康检查免鉴权
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        # 缺失/错误 Token 返回 401
        assert client.get("/api/v1/snapshot").status_code == 401
        assert client.get("/api/v1/snapshot", headers={"X-Local-Token": "wrong"}).status_code == 401

        # summary 视图严格不含 detail 和 actions
        summary_res = client.get("/api/v1/snapshot?view=summary", headers=headers)
        assert summary_res.status_code == 200
        summary_data = summary_res.json()
        assert summary_data["global_stats"]["agency_configured_total"] == 1
        assert "agency_breakdown" not in summary_data["global_stats"]
        assert len(summary_data["modules"]) == 3
        for m in summary_data["modules"]:
            assert "detail" not in m
            assert "actions" not in m

        # detail 视图包含完整字段
        detail_res = client.get("/api/v1/snapshot?view=detail", headers=headers)
        assert detail_res.status_code == 200
        detail_data = detail_res.json()
        assert detail_data["global_stats"]["agency_configured_total"] == 1
        assert detail_data["global_stats"]["agency_breakdown"] == [{
            "module_id": "mock_agency_01", "name": DEFAULT_MODULES_CONFIG["modules"][2]["name"],
            "cny_withdrawable": 3420.5, "month_new_users": None,
        }]
        for m in detail_data["modules"]:
            assert "detail" in m
            assert "actions" in m


def test_ws_channel_isolation_and_disconnect_zero_count(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    headers = {"X-Local-Token": "test-secret-token"}

    with TestClient(app) as client:
        # 1. summary 频道首帧和增量推送均不得包含 detail 与 actions
        with client.websocket_connect("/ws?channel=summary&token=test-secret-token") as ws_summary:
            init_msg = ws_summary.receive_json()
            assert init_msg["type"] == "initial_snapshot"
            assert init_msg["global_stats"]["agency_configured_total"] == 1
            assert "agency_breakdown" not in init_msg["global_stats"]
            assert len(init_msg["modules"]) == 3
            for m in init_msg["modules"]:
                assert "detail" not in m
                assert "actions" not in m

            # 触发动作，确认 summary 增量推送仍不含 detail/actions
            act_res = client.post(
                "/api/v1/modules/mock_agency_01/action",
                headers=headers,
                json={"action_id": "set_warn", "payload": {}},
            )
            assert act_res.status_code == 200
            assert act_res.json()["ok"] is True

            # 读取直到收到 mock_agency_01 的 warn 更新，同时断言期间所有 summary 推送均不含 detail/actions
            found_warn = False
            for _ in range(10):
                update_msg = ws_summary.receive_json()
                assert update_msg["type"] == "snapshot_update"
                assert "detail" not in update_msg["module"]
                assert "actions" not in update_msg["module"]
                assert "agency_breakdown" not in update_msg["global_stats"]
                if (
                    update_msg["module"]["module_id"] == "mock_agency_01"
                    and update_msg["module"]["status"] == "warn"
                ):
                    assert update_msg["global_stats"]["agency_configured_total"] == 1
                    assert update_msg["global_stats"]["agency_ok"] == 0
                    found_warn = True
                    break
            assert found_warn is True
            assert client.post("/api/v1/system/mute", headers=headers, json={"duration_sec": 3600}).status_code == 200
            mute_msg = _receive_type(ws_summary, "global_stats_update")
            assert "agency_breakdown" not in mute_msg["global_stats"]

        # 2. 连接 detail 频道并验证活跃连接数，断开后 detail 连接数必须归零
        with client.websocket_connect("/ws?channel=detail&token=test-secret-token") as ws_detail:
            detail_init = ws_detail.receive_json()
            assert detail_init["type"] == "initial_snapshot"
            assert "detail" in detail_init["modules"][0]
            assert "actions" in detail_init["modules"][0]
            rows = detail_init["global_stats"]["agency_breakdown"]
            assert rows[0]["module_id"] == "mock_agency_01"
            assert rows[0]["cny_withdrawable"] == detail_init["global_stats"]["cny_withdrawable_total"]

            act_res = client.post(
                "/api/v1/modules/mock_agency_01/action", headers=headers, json={"action_id": "set_ok", "payload": {}},
            )
            assert act_res.status_code == 200 and act_res.json()["ok"] is True
            update_msg = _receive_type(ws_detail, "snapshot_update", module_id="mock_agency_01")
            assert update_msg["global_stats"]["agency_breakdown"][0]["cny_withdrawable"] == 3420.5
            assert client.post("/api/v1/system/mute", headers=headers, json={"duration_sec": 0}).status_code == 200
            mute_msg = _receive_type(ws_detail, "global_stats_update")
            assert mute_msg["global_stats"]["agency_breakdown"][0]["cny_withdrawable"] == 3420.5

            stats_active = client.get("/api/v1/debug/ws-stats", headers=headers).json()
            assert stats_active["detail"] == 1

        stats_closed = client.get("/api/v1/debug/ws-stats", headers=headers).json()
        assert stats_closed["detail"] == 0
        assert stats_closed["summary"] == 0


def test_uvicorn_logs_redact_websocket_tokens(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with TestClient(_make_test_app(tmp_path)), caplog.at_level(logging.INFO):
        logging.getLogger("uvicorn.error").info('WebSocket %s accepted', "/ws?channel=detail&token=fixture-secret")
        logging.getLogger("uvicorn.access").info('%s "%s %s HTTP/%s" %d', "loopback", "GET", "/ws?%74oken=rejected-secret", "1.1", 403)

    assert "fixture-secret" not in caplog.text
    assert "rejected-secret" not in caplog.text
    assert "/ws?channel=detail&token=[REDACTED]" in caplog.text
    assert "/ws?%74oken=[REDACTED]" in caplog.text


def test_httpx_logs_keep_origin_and_status_without_url_credentials(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    parts = ("fixture-user", "fixture-password", "fixture-path", "fixture-query", "fixture-reason")
    user, password, path, query, reason = parts

    def success(request: httpx.Request) -> httpx.Response:
        assert password in str(request.url)
        assert query in str(request.url)
        return httpx.Response(200, extensions={"reason_phrase": reason.encode()})

    with (
        TestClient(_make_test_app(tmp_path)),
        caplog.at_level(logging.INFO, logger="httpx"),
        httpx.Client(transport=httpx.MockTransport(success)) as client,
    ):
        response = client.get(f"https://{user}:{password}@example.invalid/{path}?signature={query}")
        assert response.status_code == 200
    assert 'HTTP Request: GET https://example.invalid "HTTP/1.1 200"' in caplog.text
    assert all(secret not in caplog.text for secret in parts)


def test_cors_allows_tauri_and_blocks_external_origins(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        allowed = client.get("/health", headers={"Origin": "http://tauri.localhost"})
        assert allowed.status_code == 200
        assert allowed.headers.get("access-control-allow-origin") == "http://tauri.localhost"

        blocked = client.get("/health", headers={"Origin": "https://evil.example.invalid"})
        assert blocked.status_code == 200
        assert "access-control-allow-origin" not in blocked.headers

def test_health_instance_is_only_in_native_loopback_check(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("JKXT_BACKEND_INSTANCE", "native-proof-fixture")
    headers = {"X-JKXT-Health-Check": "1"}
    with TestClient(_make_test_app(tmp_path), base_url="http://127.0.0.1:18776") as client:
        assert client.get("/health").json() == {"status": "ok"}
        for host in ("127.0.0.1:18776", "localhost:12345", "[::1]:18776"):
            checked = client.get("/health", headers={**headers, "Host": host})
            assert checked.json() == {"status": "ok", "instance": "native-proof-fixture"}
            assert checked.headers["cache-control"] == "no-store"
        for extra in (
            {"Origin": "http://tauri.localhost"},
            {"Origin": "https://example.invalid"},
            {"Sec-Fetch-Site": "same-origin"},
            {"Sec-Fetch-Mode": "no-cors"},
            {"Host": "rebound.example.invalid"},
        ):
            assert client.get("/health", headers={**headers, **extra}).json() == {"status": "ok"}
