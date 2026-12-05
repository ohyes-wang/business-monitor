from __future__ import annotations

import asyncio
import sys
import threading
import time
import tracemalloc
from pathlib import Path

import httpx
import pytest

from agent_probe import server_probe

from agent_probe.server_probe import (
    check_services_in_proc,
    compute_net_kbps,
    create_probe_server,
    parse_proc_net_dev,
)


def _sample_metrics() -> dict:
    return {
        "cpu_percent": 22.5,
        "mem_percent": 48.0,
        "disk_percent": 35.2,
        "load_1m": 0.42,
        "net_rx_kbps": 128.4,
        "net_tx_kbps": 64.2,
        "services": {"proxy_daemon": True},
        "collected_at": int(time.time()),
        "platform": "linux",
    }


@pytest.mark.asyncio
async def test_probe_auth_401_403_and_cached_nonblocking(capsys) -> None:
    server, collector = create_probe_server(
        host="127.0.0.1",
        port=0,
        token="probe-secret-token-123",
        interval_sec=2.0,
        verbose=True,
        sample_fn=_sample_metrics,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            r_health = await client.get(f"{base_url}/healthz")
            assert r_health.status_code == 200

            r_401 = await client.get(f"{base_url}/metrics?token=not-for-probe-logs")
            assert r_401.status_code == 401

            r_403 = await client.get(
                f"{base_url}/metrics", headers={"Authorization": "Bearer wrong-token"}
            )
            assert r_403.status_code == 403

            t0 = time.perf_counter()
            r_200 = await client.get(
                f"{base_url}/metrics",
                headers={"Authorization": "Bearer probe-secret-token-123"},
            )
            elapsed = time.perf_counter() - t0
            assert r_200.status_code == 200
            data = r_200.json()
            assert data["cpu_percent"] == 22.5
            assert data["net_rx_kbps"] == 128.4
            # 缓存直出不得阻塞 1 秒
            assert elapsed < 0.3
    finally:
        server.shutdown()
        server.server_close()
        collector.stop()
    assert "not-for-probe-logs" not in capsys.readouterr().err


def test_probe_linux_proc_helpers(tmp_path: Path) -> None:
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir()

    # 构造探针自身 PID 目录，命令行包含 --services nginx（必须被跳过，不得误报）
    own_pid = 1001
    own_dir = proc_dir / str(own_pid)
    own_dir.mkdir()
    (own_dir / "cmdline").write_bytes(b"python3\x00server_probe.py\x00--services\x00nginx\x00")

    # 构造真实守护进程目录，带 NUL 分隔
    svc_dir = proc_dir / "2002"
    svc_dir.mkdir()
    (svc_dir / "cmdline").write_bytes(b"/usr/bin/redis-server\x00127.0.0.1:6379\x00")

    svc_status = check_services_in_proc(
        ["nginx", "redis-server"], proc_root=proc_dir, self_pid=own_pid
    )
    assert svc_status["nginx"] is False
    assert svc_status["redis-server"] is True

    # 测试 /proc/net/dev 解析：默认排除 lo，且支持指定网卡与计数器重置防负数
    net_dev_text = (
        "Inter-|   Receive                                                |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets\n"
        "    lo: 99999999  100    0    0    0     0          0         0 99999999  100\n"
        "  eth0: 102400    100    0    0    0     0          0         0 204800    100\n"
        "  eth1: 10240     10     0    0    0     0          0         0 20480     10\n"
    )
    assert parse_proc_net_dev(net_dev_text) == (112640, 225280)
    assert parse_proc_net_dev(net_dev_text, iface="eth0") == (102400, 204800)
    # 计数器回绕重置 (curr < prev) 不得产生负数
    assert compute_net_kbps((500000, 500000), (1000, 2000), 2.0) == (0.0, 0.0)


@pytest.mark.asyncio
async def test_probe_stress_concurrency_and_resource_footprint() -> None:
    server, collector = create_probe_server(
        host="127.0.0.1",
        port=0,
        token="stress-token",
        interval_sec=0.5,
        sample_fn=_sample_metrics,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    tracemalloc.start()
    try:
        url = f"http://127.0.0.1:{port}/metrics"
        headers = {"Authorization": "Bearer stress-token"}
        cpu_t0 = time.process_time()
        wall_t0 = time.perf_counter()

        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            responses = await asyncio.gather(*(client.get(url, headers=headers) for _ in range(120)))

        wall_elapsed = time.perf_counter() - wall_t0
        cpu_elapsed = time.process_time() - cpu_t0
        current_mem, peak_mem = tracemalloc.get_traced_memory()

        assert all(r.status_code == 200 for r in responses)
        print(
            f"[probe stress] 120 reqs: wall={wall_elapsed:.3f}s, "
            f"process_cpu={cpu_elapsed:.3f}s, peak_mem={peak_mem / 1024 / 1024:.2f}MB, "
            f"curr_mem={current_mem / 1024 / 1024:.2f}MB"
        )
    finally:
        tracemalloc.stop()
        server.shutdown()
        server.server_close()
        collector.stop()

def test_probe_cli_requires_a_token_before_binding(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["server_probe.py"])
    monkeypatch.delenv("PROBE_TOKEN", raising=False)
    monkeypatch.setattr(server_probe, "create_probe_server", lambda **_: pytest.fail("missing token must not open a socket"))
    with pytest.raises(SystemExit) as exc:
        server_probe.main()
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "PROBE_TOKEN" in output.err


def test_probe_cli_defaults_to_loopback_and_does_not_print_token(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["server_probe.py"])
    monkeypatch.setenv("PROBE_HOST", "")
    monkeypatch.setenv("PROBE_TOKEN", "configured-token-fixture")
    calls = []

    class FakeProbe:
        def serve_forever(self):
            pass

        def shutdown(self):
            pass

        def server_close(self):
            pass

        def stop(self):
            pass

    def create(**arguments):
        calls.append(arguments)
        return FakeProbe(), FakeProbe()

    monkeypatch.setattr(server_probe, "create_probe_server", create)
    server_probe.main()
    assert calls[0]["host"] == "127.0.0.1"
    assert calls[0]["token"] == "configured-token-fixture"
    output = capsys.readouterr()
    assert "configured-token-fixture" not in output.out + output.err
