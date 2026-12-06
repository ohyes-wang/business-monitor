from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from backend.core.config import AppConfig
from backend.core.scheduler import MonitorScheduler
from backend.core.secret_store import InMemoryMasterKeyProvider, SecretStore
from backend.core.storage import AsyncStorage
from backend.core.ws_hub import WebSocketHub
from backend.main import create_app
from backend.plugins.agency_base import BaseAgencyPlugin
from backend.plugins.agency_demo import DemoAgencyPlugin


class _AgencyMockState:
    def __init__(self) -> None:
        self.platforms: dict[str, dict[str, Any]] = {
            "p1": {
                "mode": "ok",
                "valid_cookie": "",
                "required_api_key": None,
                "balance": 1200.5,
                "orders_today": 42,
                "pending_tickets": 1,
                "slow_sec": 1.25,
                "requests": [],
            },
            "p2": {
                "mode": "ok",
                "valid_cookie": "",
                "required_api_key": None,
                "balance": 300.0,
                "orders_today": 18,
                "pending_tickets": 4,
                "slow_sec": 0.15,
                "requests": [],
            },
        }
        self.lock = threading.Lock()


def _start_mock_agency_server(state: _AgencyMockState) -> tuple[ThreadingHTTPServer, int]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, data: dict[str, Any]) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            raw_path = self.path.split("?", 1)[0]
            parts = [p for p in raw_path.split("/") if p]
            pid = parts[0] if parts and parts[0] in state.platforms else "p1"
            cookie = self.headers.get("Cookie", "")
            api_key = self.headers.get("X-Api-Key", "")

            with state.lock:
                cfg = dict(state.platforms[pid])
                state.platforms[pid]["requests"].append(
                    {"ts": time.monotonic(), "cookie": cookie, "api_key": api_key, "path": raw_path}
                )

            mode = cfg["mode"]
            if mode == "slow":
                time.sleep(float(cfg.get("slow_sec", 1.25)))
                self._send_json(
                    200,
                    {
                        "code": 0,
                        "balance": cfg["balance"],
                        "orders_today": cfg["orders_today"],
                        "pending_tickets": cfg["pending_tickets"],
                    },
                )
                return
            if mode == "empty_json":
                self._send_json(200, {})
                return
            if mode == "missing_fields":
                self._send_json(200, {"code": 0, "balance": 100.0})
                return
            if mode == "biz_err_500":
                self._send_json(200, {"code": 500, "message": "internal business error"})
                return
            if mode == "biz_code_bool":
                self._send_json(200, {"code": False, "balance": 100.0, "orders_today": 1, "pending_tickets": 0})
                return
            if mode == "ok_null":
                self._send_json(200, {"ok": None, "balance": 100.0, "orders_today": 1, "pending_tickets": 0})
                return
            if mode == "ok_zero":
                self._send_json(200, {"ok": 0, "balance": 100.0, "orders_today": 1, "pending_tickets": 0})
                return
            if mode == "success_null":
                self._send_json(200, {"success": None, "balance": 100.0, "orders_today": 1, "pending_tickets": 0})
                return
            if mode == "success_zero":
                self._send_json(200, {"success": 0, "balance": 100.0, "orders_today": 1, "pending_tickets": 0})
                return
            if mode == "401":
                self._send_json(401, {"message": "unauthorized"})
                return
            if mode == "403":
                self._send_json(403, {"message": "forbidden"})
                return
            if mode == "redirect_login":
                self.send_response(302)
                self.send_header("Location", "https://partner.example.com/auth/login?next=/overview")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if mode == "redirect_relative_login":
                # 相对 Location: login（基于 /p1/overview 解析为 /p1/login）
                self.send_response(302)
                self.send_header("Location", "login")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if mode == "redirect_biz_auth_path":
                self.send_response(302)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{self.server.server_address[1]}/p1/api/auth-status/overview",
                )
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if mode == "biz_expired":
                self._send_json(200, {"code": 40101, "message": "未登录或会话已过期"})
                return

            if cfg["valid_cookie"] and cookie != cfg["valid_cookie"]:
                self._send_json(401, {"message": "invalid cookie"})
                return
            if cfg["required_api_key"] and api_key != cfg["required_api_key"]:
                self._send_json(403, {"message": "invalid api key"})
                return

            self._send_json(
                200,
                {
                    "code": 0,
                    "ok": True,
                    "success": True,
                    "data": {
                        "balance": cfg["balance"],
                        "orders_today": cfg["orders_today"],
                        "pending_tickets": cfg["pending_tickets"],
                    },
                },
            )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def _recv_ws_until(
    ws: Any,
    predicate: Callable[[dict[str, Any]], bool],
    collected: list[str],
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """在明确超时内从 TestClient WebSocket 等待满足条件的事件，超时立即关闭连接并退出，绝不卡死。"""
    deadline = time.monotonic() + timeout_sec
    pool = ThreadPoolExecutor(max_workers=1)
    timed_out = False
    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                raise AssertionError("等待目标 WebSocket 事件超时")
            fut = pool.submit(ws.receive_text)
            try:
                raw = fut.result(timeout=rem)
            except FuturesTimeoutError as exc:
                timed_out = True
                raise AssertionError("等待目标 WebSocket 事件超时") from exc
            collected.append(raw)
            msg = json.loads(raw)
            if predicate(msg):
                return msg
    finally:
        if timed_out:
            try:
                ws.close()
            except Exception:
                pass
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True)


@pytest.mark.asyncio
async def test_agency_validation_prod_guard_and_secret_isolation(tmp_path: Path) -> None:
    mock_state = _AgencyMockState()
    srv, port = _start_mock_agency_server(mock_state)
    store = SecretStore(tmp_path / "secrets.enc", InMemoryMasterKeyProvider())
    sid_part = uuid.uuid4().hex
    sub_part = uuid.uuid4().hex
    composite_cookie = f"sid={sid_part}; sub_tok={sub_part}"
    store.set_secret("ag_prod", "cookie", composite_cookie)

    try:
        plugin_prod = DemoAgencyPlugin(
            "ag_prod",
            "正式代理平台",
            {
                "category": "agency",
                "poll_interval_sec": 30,
                "timeout_sec": 2,
                "params": {
                    "allow_short_interval": True,
                    "endpoint_url": f"http://127.0.0.1:{port}/p1/api/auth-status/overview",
                    "balance_warn": 1500.0,
                    "ticket_warn": 3,
                    "headers": {"Cookie": "yaml_evil_cookie", "X-Api-Key": "yaml_evil_key",
                                "X-Private-Key": "fixture-private", "AccessToken": "fixture-access",
                                "X-Sig": "fixture-sig", "X-Fixture": "fixture-private-alias", "X-Team": "ops"},
                    "secret_headers": ["Cookie", "X-Api-Key", "x-fixture"],
                    "proxy": {
                        "enabled": True,
                        "protocol": "http",
                        "host": "127.0.0.1",
                        "port": 8080,
                        "password": "yaml_plain_password",
                    },
                },
            },
            secret_store=store,
        )
        assert plugin_prod.poll_interval_sec >= 180
        assert plugin_prod.min_retry_interval_sec >= 180
        assert plugin_prod.headers == {"X-Team": "ops"}
        assert "Cookie" not in plugin_prod.secret_header_names
        assert plugin_prod._resolve_proxy_url() == "http://127.0.0.1:8080"
        plugin_prod.proxy_cfg["enabled"] = False

        snap_warn = await plugin_prod.poll()
        assert snap_warn["status"] == "warn"
        assert snap_warn["summary"]["alert_fingerprint"] == "balance_warn"

        # 正常 200 业务接口路径含 /login/statistics 时不得被误判为 auth_expired
        plugin_stats = DemoAgencyPlugin(
            "ag_prod",
            "正常统计接口",
            {
                "category": "agency",
                "poll_interval_sec": 180,
                "timeout_sec": 2,
                "params": {
                    "endpoint_url": f"http://127.0.0.1:{port}/p1/api/login/statistics",
                    "balance_warn": 1500.0,
                },
            },
            secret_store=store,
        )
        snap_stats = await plugin_stats.poll()
        assert snap_stats["status"] == "warn"

        # 覆盖 401 / 403 / 绝对登录跳转 / 相对 Location: login / 业务未登录码
        for mode in ("401", "403", "redirect_login", "redirect_relative_login", "biz_expired"):
            mock_state.platforms["p1"]["mode"] = mode
            snap_auth = await plugin_prod.poll()
            assert snap_auth["status"] == "auth_expired", f"mode={mode} failed"

        # 302 跳转至含 auth-status 的业务路径不误判为 auth_expired
        mock_state.platforms["p1"]["mode"] = "redirect_biz_auth_path"
        snap_redir_biz = await plugin_prod.poll()
        assert snap_redir_biz["status"] == "error"

        # 空 JSON / 缺字段 / 业务码错误 / 布尔 code / 无效 ok|success 标识均必须判 error
        for mode in (
            "empty_json",
            "missing_fields",
            "biz_err_500",
            "biz_code_bool",
            "ok_null",
            "ok_zero",
            "success_null",
            "success_zero",
        ):
            mock_state.platforms["p1"]["mode"] = mode
            snap_bad = await plugin_prod.poll()
            assert snap_bad["status"] == "error", f"mode={mode} got {snap_bad['status']}"

        # 异常原文包含复合 Cookie 与子值时，raw_error / alert_msg 绝对脱敏
        async def _boom_with_cookie(*args, **kwargs):
            raise RuntimeError(f"leak full={composite_cookie} and sub={sub_part}")

        plugin_prod.fetch_agency_data = _boom_with_cookie  # type: ignore[method-assign]
        snap_exc = await plugin_prod.poll()
        assert snap_exc["status"] == "error"
        dumped_exc = json.dumps(snap_exc, ensure_ascii=False)
        assert composite_cookie not in dumped_exc
        assert sid_part not in dumped_exc
        assert sub_part not in dumped_exc
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_scheduler_manual_refresh_and_recovery_timing_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BaseAgencyPlugin, "_TEST_ALLOW_SHORT_INTERVAL", True)
    mock_state = _AgencyMockState()
    srv, port = _start_mock_agency_server(mock_state)
    store = SecretStore(tmp_path / "secrets.enc", InMemoryMasterKeyProvider())
    store.set_secret("ag_race", "cookie", "good-cookie")
    mock_state.platforms["p1"]["valid_cookie"] = "good-cookie"

    plugin = DemoAgencyPlugin(
        "ag_race",
        "竞态测试平台",
        {
            "category": "agency",
            "poll_interval_sec": 0.30,
            "timeout_sec": 2,
            "params": {"endpoint_url": f"http://127.0.0.1:{port}/p1/overview"},
        },
        secret_store=store,
    )

    storage = AsyncStorage(tmp_path / "race.db")
    await storage.init()
    ws_hub = WebSocketHub()
    scheduler = MonitorScheduler(plugins=[plugin], storage=storage, ws_hub=ws_hub, secret_store=store)

    try:
        await scheduler.start()
        for _ in range(50):
            if len(mock_state.platforms["p1"]["requests"]) >= 1:
                break
            await asyncio.sleep(0.02)
        assert len(mock_state.platforms["p1"]["requests"]) == 1

        # 1. 让手动 force_poll 持有 op_lock 持续 0.36s（跨过 0.30s 定时器到期窗口）
        mock_state.platforms["p1"]["mode"] = "slow"
        mock_state.platforms["p1"]["slow_sec"] = 0.36

        t_manual_start = time.monotonic()
        res_fp = await scheduler.execute_action("ag_race", "force_poll", {})
        t_manual_end = time.monotonic()
        assert res_fp["ok"] is True
        # 持锁期间定时器虽到期，但绝不得触发第二次请求
        assert len(mock_state.platforms["p1"]["requests"]) == 2
        assert (t_manual_end - t_manual_start) >= 0.32

        mock_state.platforms["p1"]["mode"] = "ok"
        # 手动刷新结束后 0.12s (< 0.30s 完整周期) 内仍不得发自动请求
        await asyncio.sleep(0.12)
        assert len(mock_state.platforms["p1"]["requests"]) == 2

        # 等待完整周期 (0.30s) 过后才自动发起第 3 次请求
        for _ in range(35):
            if len(mock_state.platforms["p1"]["requests"]) >= 3:
                break
            await asyncio.sleep(0.02)
        assert len(mock_state.platforms["p1"]["requests"]) >= 3
        assert (mock_state.platforms["p1"]["requests"][2]["ts"] - t_manual_end) >= 0.24

        # 2. poll-all 同样只发一次请求且重新计算周期
        count_before_all = len(mock_state.platforms["p1"]["requests"])
        await scheduler.trigger_poll_all()
        assert len(mock_state.platforms["p1"]["requests"]) == count_before_all + 1
        await asyncio.sleep(0.10)
        assert len(mock_state.platforms["p1"]["requests"]) == count_before_all + 1

        # 3. 模拟 auth_expired 挂起后手动刷新零请求，更新恢复后首次等待期间即便早唤醒也不发第二次
        mock_state.platforms["p1"]["mode"] = "401"
        await scheduler.trigger_poll("ag_race")
        assert scheduler.get_state("ag_race").suspended is True  # type: ignore[union-attr]
        suspended_count = len(mock_state.platforms["p1"]["requests"])
        assert (await scheduler.execute_action("ag_race", "force_poll", {}))["ok"] is False
        await scheduler.trigger_poll_all()
        assert len(mock_state.platforms["p1"]["requests"]) == suspended_count

        mock_state.platforms["p1"]["mode"] = "ok"
        rec_res = await scheduler.execute_action(
            "ag_race", "update_cookie", {"value": "good-cookie"}
        )
        assert rec_res["ok"] is True
        rec_count = len(mock_state.platforms["p1"]["requests"])
        assert rec_count == suspended_count + 1
        # 故意早唤醒 wake_event：在完整周期到期前不得触发第二次请求
        scheduler._wake_events["ag_race"].set()
        await asyncio.sleep(0.08)
        assert len(mock_state.platforms["p1"]["requests"]) == rec_count
        for _ in range(35):
            if len(mock_state.platforms["p1"]["requests"]) > rec_count:
                break
            await asyncio.sleep(0.02)
        assert len(mock_state.platforms["p1"]["requests"]) > rec_count
    finally:
        await scheduler.stop()
        await storage.close()
        srv.shutdown()
        srv.server_close()


def test_agency_full_closed_loop_audit_and_dual_instances(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BaseAgencyPlugin, "_TEST_ALLOW_SHORT_INTERVAL", True)
    caplog.set_level(logging.DEBUG)

    mock_state = _AgencyMockState()
    c1_sid = uuid.uuid4().hex
    c1_sub = uuid.uuid4().hex
    valid_c1 = f"sid={c1_sid}; sub={c1_sub}"
    valid_c2 = f"c2_{uuid.uuid4().hex}"
    bad_c1 = f"bad_c1_{uuid.uuid4().hex}"
    api_key_1 = f"apikey_{uuid.uuid4().hex}"
    mock_state.platforms["p1"]["valid_cookie"] = valid_c1
    mock_state.platforms["p1"]["required_api_key"] = api_key_1
    mock_state.platforms["p2"]["valid_cookie"] = valid_c2

    srv, port = _start_mock_agency_server(mock_state)
    store = SecretStore(tmp_path / "secrets.enc", InMemoryMasterKeyProvider())
    expired_c1 = f"expired_{uuid.uuid4().hex}"
    store.set_secret("agency_demo_01", "cookie", expired_c1)
    store.set_secret("agency_demo_01", "header:X-Api-Key", api_key_1)
    store.set_secret("agency_demo_02", "cookie", valid_c2)

    cfg = AppConfig(
        host="127.0.0.1",
        port=18999,
        sqlite_path="data/test_agency.db",
        base_dir=tmp_path,
        modules=[
            {
                "module_id": "agency_demo_01",
                "type": "agency_demo",
                "category": "agency",
                "name": "代理后台一号",
                "enabled": True,
                "poll_interval_sec": 0.15,
                "timeout_sec": 1,
                "params": {
                    "endpoint_url": f"http://127.0.0.1:{port}/p1/overview",
                    "balance_warn": 500,
                    "ticket_warn": 3,
                    "secret_headers": ["X-Api-Key"],
                },
            },
            {
                "module_id": "agency_demo_02",
                "type": "agency_demo",
                "category": "agency",
                "name": "代理后台二号",
                "enabled": True,
                "poll_interval_sec": 5,
                "timeout_sec": 1,
                "params": {
                    "endpoint_url": f"http://127.0.0.1:{port}/p2/overview",
                    "balance_warn": 500,
                    "ticket_warn": 3,
                },
            },
        ],
    )

    token = "test-agency-token"
    headers = {"X-Local-Token": token}
    app = create_app(config=cfg, local_token=token, secret_store=store)

    ws_summary_msgs: list[str] = []
    ws_detail_msgs: list[str] = []
    live_wal_bytes = b""

    try:
        with TestClient(app) as client:
            with (
                client.websocket_connect(f"/ws?channel=summary&token={token}") as ws_sum,
                client.websocket_connect(f"/ws?channel=detail&token={token}") as ws_det,
            ):
                # 1. 验证双频道在超时内均收到初始帧或更新中 agency_demo_01 的 auth_expired 失败状态
                def _is_mod1_fail(msg: dict[str, Any]) -> bool:
                    if msg.get("type") == "initial_snapshot":
                        return any(
                            m.get("module_id") == "agency_demo_01"
                            and m.get("status") in ("auth_expired", "error")
                            for m in msg.get("modules", [])
                        )
                    if msg.get("type") == "snapshot_update":
                        m = msg.get("module", {})
                        return m.get("module_id") == "agency_demo_01" and m.get("status") in (
                            "auth_expired",
                            "error",
                        )
                    return False

                _recv_ws_until(ws_sum, _is_mod1_fail, ws_summary_msgs, timeout_sec=3.0)
                _recv_ws_until(ws_det, _is_mod1_fail, ws_detail_msgs, timeout_sec=3.0)

                # 2. 挂起后连续 >=3 周期 + force_poll + poll-all 零请求
                count_at_suspend = len(mock_state.platforms["p1"]["requests"])
                assert count_at_suspend == 1
                time.sleep(0.50)
                assert (
                    client.post(
                        "/api/v1/modules/agency_demo_01/action",
                        headers=headers,
                        json={"action_id": "force_poll", "payload": {}},
                    ).json()["ok"]
                    is False
                )
                client.post("/api/v1/system/poll-all", headers=headers)
                assert len(mock_state.platforms["p1"]["requests"]) == count_at_suspend

                # 3. 错误 Cookie / 无效业务 ok=0 / 超时均保持挂起，且返回脱敏 ok:false
                res_bad = client.post(
                    "/api/v1/modules/agency_demo_01/action",
                    headers=headers,
                    json={"action_id": "update_cookie", "payload": {"value": f"  {bad_c1}  "}},
                )
                assert res_bad.json()["ok"] is False and bad_c1 not in res_bad.text

                mock_state.platforms["p1"]["mode"] = "ok_zero"
                res_ok_zero = client.post(
                    "/api/v1/modules/agency_demo_01/action",
                    headers=headers,
                    json={"action_id": "update_cookie", "payload": {"value": valid_c1}},
                )
                assert res_ok_zero.json()["ok"] is False

                mock_state.platforms["p1"]["mode"] = "slow"
                res_to = client.post(
                    "/api/v1/modules/agency_demo_01/action",
                    headers=headers,
                    json={"action_id": "update_cookie", "payload": {"value": valid_c1}},
                )
                assert res_to.json()["ok"] is False and valid_c1 not in res_to.text

                # 4. 正确 Cookie 恢复 ok，且双频道均收到明确恢复事件
                mock_state.platforms["p1"]["mode"] = "ok"
                res_ok = client.post(
                    "/api/v1/modules/agency_demo_01/action",
                    headers=headers,
                    json={"action_id": "update_cookie", "payload": {"value": f" \n {valid_c1} \t "}},
                )
                assert res_ok.json()["ok"] is True

                def _is_mod1_recovered(msg: dict[str, Any]) -> bool:
                    if msg.get("type") == "snapshot_update":
                        m = msg.get("module", {})
                        return m.get("module_id") == "agency_demo_01" and m.get("status") == "ok"
                    return False

                _recv_ws_until(ws_sum, _is_mod1_recovered, ws_summary_msgs, timeout_sec=3.0)
                _recv_ws_until(ws_det, _is_mod1_recovered, ws_detail_msgs, timeout_sec=3.0)

                # 5. 连接仍开启时强制要求 WAL 存在且有实际写入内容
                wal_path = tmp_path / "data" / "test_agency.db-wal"
                assert wal_path.exists(), "SQLite 连接活跃期间 WAL 文件必须存在"
                live_wal_bytes = wal_path.read_bytes()
                assert len(live_wal_bytes) > 0, "SQLite WAL 必须包含实际写入内容"

                sum_snap = client.get("/api/v1/snapshot?view=summary", headers=headers).json()
                det_snap = client.get("/api/v1/snapshot?view=detail", headers=headers).json()
                alerts_snap = client.get("/api/v1/alerts", headers=headers).json()

                assert {m["module_id"] for m in sum_snap["modules"]} == {"agency_demo_01", "agency_demo_02"}
                assert {m["module_id"] for m in det_snap["modules"]} == {"agency_demo_01", "agency_demo_02"}
                assert sum_snap["global_stats"]["agency_total"] == 2
                assert sum_snap["global_stats"]["agency_balance_total"] == 1500.5

        # 6. 全链路明文残留审计（密文库、SQLite 主库、运行中 WAL、REST、双频道 WS、日志）
        sensitive_tokens = [valid_c1, c1_sid, c1_sub, valid_c2, bad_c1, expired_c1, api_key_1]
        for raw_blob in [
            (tmp_path / "secrets.enc").read_bytes(),
            (tmp_path / "data" / "test_agency.db").read_bytes(),
            live_wal_bytes,
        ]:
            for sec in sensitive_tokens:
                assert sec.encode("utf-8") not in raw_blob

        combined_text = "\n".join(
            [
                json.dumps(sum_snap, ensure_ascii=False),
                json.dumps(det_snap, ensure_ascii=False),
                json.dumps(alerts_snap, ensure_ascii=False),
                *ws_summary_msgs,
                *ws_detail_msgs,
                caplog.text,
            ]
        )
        for sec in sensitive_tokens:
            assert sec not in combined_text
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_scheduler_handles_secret_store_read_error_without_task_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BaseAgencyPlugin, "_TEST_ALLOW_SHORT_INTERVAL", True)
    store = SecretStore(tmp_path / "secrets.enc", InMemoryMasterKeyProvider())
    store.set_secret("ag_err", "cookie", "valid-cookie")

    plugin = DemoAgencyPlugin(
        "ag_err",
        "读库异常测试",
        {
            "category": "agency",
            "poll_interval_sec": 0.1,
            "timeout_sec": 1,
            "params": {"endpoint_url": "http://127.0.0.1:1/api/overview"},
        },
        secret_store=store,
    )

    def _fail_get_secret(*args, **kwargs):
        raise OSError("Simulated vault I/O failure")

    monkeypatch.setattr(store, "get_secret", _fail_get_secret)

    storage = AsyncStorage(tmp_path / "err.db")
    await storage.init()
    ws_hub = WebSocketHub()
    scheduler = MonitorScheduler(
        plugins=[plugin],
        storage=storage,
        ws_hub=ws_hub,
        secret_store=store,
        base_backoff_sec=0.05,
        max_backoff_sec=0.1,
    )
    try:
        await scheduler.start()
        await asyncio.sleep(0.25)
        st = scheduler.get_state("ag_err")
        assert st is not None
        assert st.snapshot is not None
        assert st.snapshot.status.value == "error"
        task = scheduler._tasks.get("ag_err")
        assert task is not None and not task.done()
    finally:
        await scheduler.stop()
        await storage.close()


def test_ws_recv_until_times_out_promptly_without_hanging(tmp_path: Path) -> None:
    store = SecretStore(tmp_path / "secrets.enc", InMemoryMasterKeyProvider())
    cfg = AppConfig(
        host="127.0.0.1",
        port=18998,
        sqlite_path="data/test_ws_timeout.db",
        base_dir=tmp_path,
        modules=[],
    )
    app = create_app(config=cfg, local_token="ws-timeout-tok", secret_store=store)
    with TestClient(app) as client:
        with client.websocket_connect("/ws?channel=summary&token=ws-timeout-tok") as ws:
            # 消费首帧 initial_snapshot
            ws.receive_text()
            t0 = time.monotonic()
            with pytest.raises(AssertionError, match="等待目标 WebSocket 事件超时"):
                _recv_ws_until(
                    ws,
                    lambda msg: msg.get("type") == "non_existent_event",
                    [],
                    timeout_sec=0.2,
                )
            elapsed = time.monotonic() - t0
            assert elapsed < 0.8
