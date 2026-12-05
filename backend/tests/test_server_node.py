from __future__ import annotations

import asyncio
import json
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_probe.server_probe import create_probe_server
from backend.core.scheduler import MonitorScheduler, StoredModuleSnapshot
from backend.core.schema import CollectionDiagnostics, MetricItem, ModuleDetail, ModuleSnapshot, ModuleStatus, ModuleSummary
from backend.core.storage import AsyncStorage
from backend.core.ws_hub import WebSocketHub
from backend.plugins import server_node
from backend.plugins.server_node import ServerNodePlugin
from backend.plugins.server_site_check import SiteCheckResult
from backend.plugins.server_ssh_probe import SshProbeError


class _MockHttpProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if "auth407" in self.path:
            body = b"Proxy Auth Required"
            self.send_response(407)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif "slow" in self.path:
            time.sleep(0.5)
            body = b"slow"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = b"proxy ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


def _start_mock_http_proxy() -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHttpProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


async def _start_mock_socks5_server(reject_auth: bool = False) -> tuple[asyncio.AbstractServer, int]:
    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            hdr = await reader.readexactly(2)
            nmethods = hdr[1]
            _ = await reader.readexactly(nmethods)
            if reject_auth:
                # 要求用户名密码认证并在校验时拒绝
                writer.write(b"\x05\x02")
                await writer.drain()
                ver = await reader.readexactly(1)
                ulen = (await reader.readexactly(1))[0]
                _ = await reader.readexactly(ulen)
                plen = (await reader.readexactly(1))[0]
                _ = await reader.readexactly(plen)
                writer.write(bytes([ver[0], 0x01]))
                await writer.drain()
                return

            writer.write(b"\x05\x00")
            await writer.drain()
            req = await reader.readexactly(4)
            atyp = req[3]
            if atyp == 1:
                await reader.readexactly(4)
            elif atyp == 3:
                dlen = (await reader.readexactly(1))[0]
                await reader.readexactly(dlen)
            elif atyp == 4:
                await reader.readexactly(16)
            await reader.readexactly(2)

            writer.write(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", 1080))
            await writer.drain()

            # 读取客户端 HTTP 请求并返回 200 OK
            await reader.read(2048)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


def _find_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.asyncio
async def test_pure_server_mode_without_tcp_or_proxy() -> None:
    server, collector = create_probe_server(
        host="127.0.0.1",
        port=0,
        token="pure-tok",
        sample_fn=lambda: {
            "cpu_percent": 31.2,
            "mem_percent": 52.4,
            "disk_percent": 40.0,
            "load_1m": 0.55,
            "net_rx_kbps": 100.0,
            "net_tx_kbps": 50.0,
            "services": {},
        },
    )
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        plugin = ServerNodePlugin(
            "srv_pure",
            "纯服务器",
            {
                "category": "server",
                "poll_interval_sec": 10,
                "timeout_sec": 3,
                "params": {
                    "probe": {"url": f"http://127.0.0.1:{port}/metrics", "token": "pure-tok"}
                },
            },
            secret_store=None,
        )
        snap = ModuleSnapshot.model_validate(await plugin.poll())
        assert snap.status == ModuleStatus.OK
        assert snap.summary.badge_label == "CPU"
        metric_keys = {m.key for m in snap.detail.metrics}
        assert {"cpu", "memory", "disk", "net_rx_kbps", "net_tx_kbps", "load_1m"}.issubset(metric_keys)
        assert "tcp_ms" not in metric_keys
        assert "proxy_latency" not in metric_keys
        assert "ssh_status" not in metric_keys
        assert snap.detail.chart_series_keys == ["cpu", "memory"]
    finally:
        server.shutdown()
        server.server_close()
        collector.stop()


_SITE_A = "https://alpha.example.invalid/"
_SITE_B = "https://beta.example.invalid/"


def _ssh_plugin() -> ServerNodePlugin:
    return ServerNodePlugin(
        "demo_node",
        "业务服务器",
        {
            "category": "server",
            "poll_interval_sec": 60,
            "timeout_sec": 13,
            "params": {
                "probe": {
                    "source": "ssh",
                    "ssh_alias": "fixture-server",
                    "timeout_sec": 9,
                    "cpu_warn": 75,
                    "mem_warn": 80,
                },
                "site_checks": [
                    {"id": "beta", "url": _SITE_B, "timeout_sec": 2.5},
                    {"id": "alpha", "url": _SITE_A},
                ],
            },
        },
        secret_store=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_id", ["alpha", "beta"])
async def test_ssh_resources_and_reversed_sites_publish_independent_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_id: str,
) -> None:
    started: set[str] = set()
    all_running = asyncio.Event()

    async def record_start(check: str) -> None:
        started.add(check)
        if started == {"ssh", "alpha", "beta"}:
            all_running.set()
        await all_running.wait()

    async def collect(alias: str, timeout_sec: float) -> dict[str, float]:
        assert (alias, timeout_sec) == ("fixture-server", 9)
        await record_start("ssh")
        return {"cpu_percent": 75, "mem_percent": 0, "load_1m": 0}

    async def check(site_id: str, url: str, timeout_sec: float) -> SiteCheckResult:
        assert (url, timeout_sec) == {"alpha": (_SITE_A, 5), "beta": (_SITE_B, 2.5)}[site_id]
        await record_start(site_id)
        if site_id == failed_id:
            return SiteCheckResult(site_id, url, 503, None, "HTTP 503")
        return SiteCheckResult(site_id, url, 200, 0.0, None)

    monkeypatch.setattr(server_node, "collect_ssh_resources", collect)
    monkeypatch.setattr(server_node, "check_site", check)
    plugin = _ssh_plugin()
    storage = AsyncStorage(tmp_path / "ssh-history.db")
    await storage.init()
    scheduler = MonitorScheduler([plugin], storage, WebSocketHub())
    try:
        snap = await asyncio.wait_for(scheduler.trigger_poll(plugin.module_id), 3)
        assert snap is not None and snap.status == ModuleStatus.WARN
        assert failed_id.upper() in (snap.summary.alert_msg or "")
        assert "CPU 75.0%" in (snap.summary.alert_msg or "")
        assert snap.detail.chart_series_keys == ["cpu", "memory", "disk", "site_beta_latency_ms", "site_alpha_latency_ms"]

        metrics = {metric.key: metric for metric in snap.detail.metrics}
        assert metrics["ssh_alias"].value == "fixture-server"
        assert metrics["ssh_alias"].numeric_value is None
        assert metrics["ssh_status"].value == "已连接"
        assert metrics["cpu"].status == ModuleStatus.WARN
        assert metrics["memory"].numeric_value == 0 and metrics["load_1m"].numeric_value == 0
        assert "disk" not in metrics
        assert metrics["site_alpha_url"].value == _SITE_A
        assert metrics["site_beta_url"].value == _SITE_B
        ok_id = "beta" if failed_id == "alpha" else "alpha"
        assert metrics[f"site_{ok_id}_result"].value == "可访问"
        assert metrics[f"site_{ok_id}_http_status"].value == "HTTP 200"
        assert metrics[f"site_{ok_id}_http_status"].numeric_value == 200
        assert metrics[f"site_{ok_id}_latency_ms"].numeric_value == 0.0
        assert metrics[f"site_{failed_id}_result"].status == ModuleStatus.WARN
        assert metrics[f"site_{failed_id}_http_status"].value == "HTTP 503"
        assert metrics[f"site_{failed_id}_latency_ms"].value == "—"

        ok_history = await storage.query_history(plugin.module_id, f"site_{ok_id}_latency_ms")
        assert len(ok_history) == 1 and ok_history[0]["numeric_value"] == 0.0
        assert not await storage.query_history(plugin.module_id, f"site_{failed_id}_latency_ms")
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_ssh_failure_preserves_successful_sites(monkeypatch: pytest.MonkeyPatch) -> None:
    async def collect(alias: str, timeout_sec: float) -> dict[str, float]:
        raise SshProbeError("ssh_timeout", "SSH 采样超时")

    async def check(site_id: str, url: str, timeout_sec: float) -> SiteCheckResult:
        return SiteCheckResult(site_id, url, 200, 2.0, None)

    monkeypatch.setattr(server_node, "collect_ssh_resources", collect)
    monkeypatch.setattr(server_node, "check_site", check)
    snap = ModuleSnapshot.model_validate(await _ssh_plugin().poll())
    assert snap.status == ModuleStatus.ERROR
    assert snap.summary.alert_fingerprint == "ssh_timeout"
    assert snap.summary.alert_msg == "SSH 采样超时"
    metrics = {metric.key: metric for metric in snap.detail.metrics}
    assert "cpu" not in metrics
    assert "cpu" in snap.detail.chart_series_keys
    assert metrics["ssh_status"].value == "采集失败"
    for site_id in ("alpha", "beta"):
        assert metrics[f"site_{site_id}_result"].value == "可访问"
        assert metrics[f"site_{site_id}_result"].status == ModuleStatus.OK


@pytest.mark.asyncio
async def test_server_node_four_scenarios_and_socks5_and_isolation() -> None:
    probe_srv, collector = create_probe_server(
        host="127.0.0.1",
        port=0,
        token="node-tok",
        sample_fn=lambda: {
            "cpu_percent": 35.0,
            "mem_percent": 55.0,
            "disk_percent": 45.0,
            "load_1m": 0.6,
            "net_rx_kbps": 200.0,
            "net_tx_kbps": 120.0,
            "services": {"sing-box": True},
        },
    )
    probe_port = probe_srv.server_address[1]
    threading.Thread(target=probe_srv.serve_forever, daemon=True).start()

    http_proxy = _start_mock_http_proxy()
    http_proxy_port = http_proxy.server_address[1]

    socks_ok_srv, socks_ok_port = await _start_mock_socks5_server(reject_auth=False)
    socks_bad_srv, socks_bad_port = await _start_mock_socks5_server(reject_auth=True)

    try:
        # 1. 探针 + TCP + SOCKS5 代理拨测全部正常 -> ok
        p_ok = ServerNodePlugin(
            "n_ok",
            "SOCKS5 正常节点",
            {
                "category": "server",
                "poll_interval_sec": 10,
                "timeout_sec": 4,
                "params": {
                    "probe": {"url": f"http://127.0.0.1:{probe_port}/metrics", "token": "node-tok"},
                    "tcp_check": {"enabled": True, "host": "127.0.0.1", "port": socks_ok_port, "timeout_sec": 2},
                    "proxy_check": {
                        "enabled": True,
                        "protocol": "socks5",
                        "host": "127.0.0.1",
                        "port": socks_ok_port,
                        "test_url": "http://example.com/",
                        "expected_status": [200],
                        "timeout_sec": 3,
                    },
                },
            },
            None,
        )
        snap_ok = ModuleSnapshot.model_validate(await p_ok.poll())
        assert snap_ok.status == ModuleStatus.OK
        assert any(m.key == "proxy_latency" and m.numeric_value is not None for m in snap_ok.detail.metrics)

        # 2. 探针失联 -> error (probe_unreachable)
        closed_port = _find_unused_port()
        p_down = ServerNodePlugin(
            "n_down",
            "探针失联节点",
            {
                "category": "server",
                "poll_interval_sec": 10,
                "timeout_sec": 2,
                "params": {
                    "probe": {"url": f"http://127.0.0.1:{closed_port}/metrics", "token": "node-tok", "timeout_sec": 0.5}
                },
            },
            None,
        )
        snap_down = ModuleSnapshot.model_validate(await p_down.poll())
        assert snap_down.status == ModuleStatus.ERROR
        assert snap_down.summary.alert_fingerprint == "probe_unreachable"

        # 3. TCP 端口不通 -> error (tcp_unreachable)
        p_tcp_fail = ServerNodePlugin(
            "n_tcp_fail",
            "TCP 不通节点",
            {
                "category": "server",
                "poll_interval_sec": 10,
                "timeout_sec": 3,
                "params": {
                    "probe": {"url": f"http://127.0.0.1:{probe_port}/metrics", "token": "node-tok"},
                    "tcp_check": {"enabled": True, "host": "127.0.0.1", "port": closed_port, "timeout_sec": 0.5},
                },
            },
            None,
        )
        snap_tcp_fail = ModuleSnapshot.model_validate(await p_tcp_fail.poll())
        assert snap_tcp_fail.status == ModuleStatus.ERROR
        assert snap_tcp_fail.summary.alert_fingerprint == "tcp_unreachable"

        # 4a. 代理拨测超时 -> error (proxy_timeout)，但并发探针的系统资源指标依然正常返回
        p_proxy_to = ServerNodePlugin(
            "n_proxy_to",
            "代理超时节点",
            {
                "category": "server",
                "poll_interval_sec": 10,
                "timeout_sec": 3,
                "params": {
                    "probe": {"url": f"http://127.0.0.1:{probe_port}/metrics", "token": "node-tok"},
                    "proxy_check": {
                        "enabled": True,
                        "protocol": "http",
                        "host": "127.0.0.1",
                        "port": http_proxy_port,
                        "test_url": "http://mock.local/slow",
                        "timeout_sec": 0.15,
                    },
                },
            },
            None,
        )
        snap_to = ModuleSnapshot.model_validate(await p_proxy_to.poll())
        assert snap_to.status == ModuleStatus.ERROR
        assert snap_to.summary.alert_fingerprint == "proxy_timeout"
        to_keys = {m.key for m in snap_to.detail.metrics}
        assert {"cpu", "memory", "disk"}.issubset(to_keys)

        # 4b. SOCKS5 代理鉴权失败 -> error (proxy_auth_failed)
        p_socks_auth = ServerNodePlugin(
            "n_socks_auth",
            "SOCKS5 鉴权失败节点",
            {
                "category": "server",
                "poll_interval_sec": 10,
                "timeout_sec": 3,
                "params": {
                    "probe": {"url": f"http://127.0.0.1:{probe_port}/metrics", "token": "node-tok"},
                    "proxy_check": {
                        "enabled": True,
                        "protocol": "socks5",
                        "host": "127.0.0.1",
                        "port": socks_bad_port,
                        "username": "u1",
                        "password": "bad_secret_password",
                        "test_url": "http://example.com/",
                        "timeout_sec": 2.0,
                    },
                },
            },
            None,
        )
        snap_auth = ModuleSnapshot.model_validate(await p_socks_auth.poll())
        assert snap_auth.status == ModuleStatus.ERROR
        assert snap_auth.summary.alert_fingerprint == "proxy_auth_failed"

        # 4c. HTTP 代理 407 鉴权失败 + 凭据脱敏审计
        secret_tok = "ultra-secret-probe-tok-999"
        secret_user = "proxyAdminUser"
        secret_pwd = "P@ssw0rd!Secret999"
        p_sanitize = ServerNodePlugin(
            "n_sanitize",
            "脱敏测试节点",
            {
                "category": "server",
                "poll_interval_sec": 10,
                "timeout_sec": 3,
                "params": {
                    "probe": {"url": f"http://127.0.0.1:{closed_port}/metrics", "token": secret_tok, "timeout_sec": 0.3},
                    "proxy_check": {
                        "enabled": True,
                        "protocol": "http",
                        "host": "127.0.0.1",
                        "port": http_proxy_port,
                        "username": secret_user,
                        "password": secret_pwd,
                        "test_url": "http://mock.local/auth407",
                        "timeout_sec": 1.0,
                    },
                },
            },
            None,
        )
        snap_san = await p_sanitize.poll()
        dumped = json.dumps(snap_san, ensure_ascii=False)
        assert secret_tok not in dumped
        assert secret_pwd not in dumped
        assert secret_user not in dumped
    finally:
        socks_ok_srv.close()
        socks_bad_srv.close()
        await socks_ok_srv.wait_closed()
        await socks_bad_srv.wait_closed()
        http_proxy.shutdown()
        http_proxy.server_close()
        probe_srv.shutdown()
        probe_srv.server_close()
        collector.stop()


@pytest.mark.asyncio
async def test_12_nodes_concurrent_scheduler(tmp_path: Path) -> None:
    probes = []
    plugins = []
    for i in range(12):
        cpu_val = 20.0 + i * 5.0 if i < 10 else 92.0  # 包含预警高负载节点
        srv, col = create_probe_server(
            host="127.0.0.1",
            port=0,
            token=f"tok-{i}",
            interval_sec=1.0,
            sample_fn=(
                lambda c=cpu_val: {
                    "cpu_percent": c,
                    "mem_percent": 45.0,
                    "disk_percent": 30.0,
                    "load_1m": 0.4,
                    "net_rx_kbps": 10.0,
                    "net_tx_kbps": 5.0,
                    "services": {},
                }
            ),
        )
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        probes.append((srv, col))
        plugins.append(
            ServerNodePlugin(
                f"node_{i:02d}",
                f"节点-{i:02d}",
                {
                    "category": "server",
                    "poll_interval_sec": 5,
                    "timeout_sec": 3,
                    "params": {
                        "probe": {
                            "url": f"http://127.0.0.1:{port}/metrics",
                            "token": f"tok-{i}",
                            "cpu_warn": 85,
                        }
                    },
                },
                None,
            )
        )

    storage = AsyncStorage(tmp_path / "nodes12.db")
    await storage.init()
    ws_hub = WebSocketHub()
    scheduler = MonitorScheduler(plugins=plugins, storage=storage, ws_hub=ws_hub)

    try:
        await scheduler.start()
        for _ in range(30):
            if len(scheduler.get_snapshots()) == 12:
                break
            await asyncio.sleep(0.1)
        snaps = scheduler.get_snapshots()
        assert len(snaps) == 12
        for i in range(12):
            st = scheduler.get_state(f"node_{i:02d}")
            assert st is not None
            assert st.poll_count >= 1
        warn_count = sum(1 for s in snaps if s.status == ModuleStatus.WARN)
        ok_count = sum(1 for s in snaps if s.status == ModuleStatus.OK)
        assert warn_count == 2
        assert ok_count == 10
    finally:
        await scheduler.stop()
        await storage.close()
        for srv, col in probes:
            srv.shutdown()
            srv.server_close()
            col.stop()


@pytest.mark.asyncio
async def test_server_node_strips_site_url_secrets_and_raw_error_details(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    signed_secret = "probe-query-canary-987654"
    internal_host = "198.51.100.77"

    async def fail_get(*_args: Any, **_kwargs: Any) -> Any:
        raise httpx.ConnectError(f"failed connecting to https://probe.example.invalid/metrics?sig={signed_secret}")

    class _FailClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_FailClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, *args: Any, **kwargs: Any) -> Any:
            return await fail_get(*args, **kwargs)

    async def fake_open_connection(_host: str, _port: int) -> Any:
        raise OSError(f"cannot reach {internal_host}:9443")

    async def fake_check_site(site_id: str, url: str, timeout_sec: float) -> SiteCheckResult:
        return SiteCheckResult(site_id, url, 200, 12.0, None)

    monkeypatch.setattr(httpx, "AsyncClient", _FailClient)
    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
    monkeypatch.setattr(server_node, "check_site", fake_check_site)

    plugin = ServerNodePlugin(
        "srv_redacted",
        "脱敏回归节点",
        {
            "category": "server",
            "poll_interval_sec": 30,
            "timeout_sec": 5,
            "params": {
                "probe": {"url": f"https://probe.example.invalid/metrics?sig={signed_secret}", "timeout_sec": 2},
                "tcp_check": {"enabled": True, "host": internal_host, "port": 9443, "timeout_sec": 1},
                "site_checks": [
                    {"id": "main", "url": f"https://user:pass@site.example.invalid/status?token={signed_secret}#frag"},
                ],
            },
        },
        secret_store=None,
    )
    snap = await plugin.poll()
    dumped = json.dumps(snap, ensure_ascii=False)
    assert signed_secret not in dumped
    assert "user:pass" not in dumped
    assert internal_host not in dumped
    metrics = {m["key"]: m["value"] for m in snap["detail"]["metrics"]}
    assert metrics["site_main_url"] == "https://site.example.invalid/status"


@pytest.mark.asyncio
async def test_restoring_server_cache_hides_historical_network_credentials(tmp_path: Path) -> None:
    module_id = "cached_server_fixture"
    url = "https://user:pass@site.example.invalid/check?sig=signature-fixture#secret-fragment"
    config = {
        "category": "server", "poll_interval_sec": 60,
        "params": {"site_checks": [{"id": "main", "url": url}]},
    }
    plugin = ServerNodePlugin(module_id, "测试节点", config, secret_store=None)
    old_snapshot = ModuleSnapshot(
        module_id=module_id, name=plugin.name, category="server",
        status="ok", updated_at=int(time.time()), poll_interval_sec=60,
        summary=ModuleSummary(badge_label="CPU", badge_value="10%", alert_level="ok"),
        detail=ModuleDetail(
            metrics=[MetricItem(key="site_main_url", label="站点", value=url)],
            raw_error="旧探针故障 https://probe.example.invalid/check?key=echoed-fixture",
        ),
    )
    cached = StoredModuleSnapshot(
        plugin_type=plugin.plugin_type, snapshot=old_snapshot,
        collection=CollectionDiagnostics(result="success"), next_poll_at=time.time() + 45,
    )
    storage = AsyncStorage(tmp_path / "cached-history.db")
    await storage.init()
    key = f"snapshot:{module_id}"
    original = cached.model_dump_json()
    await storage.set_kv(key, original)
    scheduler = MonitorScheduler([plugin], storage, WebSocketHub())
    try:
        await scheduler.start()
        restored, = scheduler.get_snapshots()
        assert restored.detail.metrics[0].value == "https://site.example.invalid/check"
        assert restored.detail.raw_error is None
        assert await storage.get_kv(key) == original
    finally:
        await scheduler.stop()
        await storage.close()
