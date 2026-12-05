from __future__ import annotations

import asyncio
import ssl
import subprocess

import httpx
import pytest

from backend.plugins import server_site_check, server_ssh_probe
from backend.plugins.server_site_check import check_site
from backend.plugins.server_ssh_probe import SshProbeError, collect_ssh_resources


_SSH_SAMPLE = b"""JKXT_SERVER_METRICS_V1
cpu_first 100 1 20 200 3 0 0 0
uptime_first 112.0
net_first 4096 8192
cpu_second 120 1 30 268 5 0 0 0
uptime_second 113.0
net_second 5120 10240
memory 1000 650
disk 0
load 1.25
JKXT_SERVER_METRICS_END
"""


def test_ssh_sample_uses_deltas_and_preserves_real_zero() -> None:
    result = server_ssh_probe._parse_sample(_SSH_SAMPLE)
    assert result == {
        "cpu_percent": 30.0,
        "mem_percent": 35.0,
        "disk_percent": 0.0,
        "load_1m": 1.25,
        "net_rx_kbps": 1.0,
        "net_tx_kbps": 2.0,
    }


def test_ssh_sample_omits_invalid_or_reset_counters() -> None:
    raw = _SSH_SAMPLE.replace(
        b"cpu_second 120 1 30 268 5 0 0 0", b"cpu_second 60 1 30 268 5 0 0 0",
    ).replace(b"net_second 5120 10240", b"net_second 1 10240")
    assert server_ssh_probe._parse_sample(raw) == {
        "mem_percent": 35.0,
        "disk_percent": 0.0,
        "load_1m": 1.25,
    }
    with pytest.raises(SshProbeError, match="格式异常"):
        server_ssh_probe._parse_sample(b"non-metric output")


@pytest.mark.asyncio
@pytest.mark.parametrize("external_cancel", [False, True])
async def test_ssh_ends_and_drains_a_timed_out_or_cancelled_process(monkeypatch, external_cancel: bool) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    class WaitingSsh:
        returncode: int | None = None

        async def communicate(self, data: bytes | None = None) -> tuple[bytes, bytes]:
            if data is not None:
                assert data == server_ssh_probe._SAMPLER
                started.set()
            await stopped.wait()
            return b"", b""

        def kill(self) -> None:
            self.returncode = -1
            stopped.set()

    async def launch(*args, **kwargs):
        assert "-oBatchMode=yes" in args
        assert "-oStrictHostKeyChecking=yes" in args
        assert args[-3:] == ("--", "server-test", "sh -s")
        assert kwargs.get("creationflags", 0) == getattr(subprocess, "DETACHED_PROCESS", 0)
        return WaitingSsh()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    if external_cancel:
        task = asyncio.create_task(collect_ssh_resources("server-test", 1))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(SshProbeError, match="采样超时"):
            await collect_ssh_resources("server-test", 0.03)
    assert stopped.is_set()


def _mock_http(monkeypatch, respond) -> None:
    client = httpx.AsyncClient

    def build(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(server_site_check.httpx, "AsyncClient", build)


@pytest.mark.asyncio
async def test_https_follows_same_site_without_reading_bodies(monkeypatch) -> None:
    requests = []

    class UnreadBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("Response body must stay unread")
            yield b""

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        if len(requests) == 1:
            return httpx.Response(301, headers={"location": "https://www.example.test/"}, stream=UnreadBody())
        return httpx.Response(200, stream=UnreadBody())

    _mock_http(monkeypatch, respond)
    result = await check_site("main", "https://example.test/", 1)
    assert [url.host for url in requests] == ["example.test", "www.example.test"]
    assert result.http_status == 200 and result.latency_ms is not None and result.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["https://jy.example.test/", "http://cs.example.test/", "https://cs.example.test:8443/"])
async def test_https_does_not_follow_redirect_outside_checked_site(monkeypatch, location: str) -> None:
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(302, headers={"location": location})

    _mock_http(monkeypatch, respond)
    result = await check_site("cs", "https://cs.example.test/", 1)
    assert len(seen) == 1
    assert result.http_status == 302 and result.failure == "重定向超出本站 HTTPS 范围"


@pytest.mark.asyncio
async def test_https_redirect_limit_is_three(monkeypatch) -> None:
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(301, headers={"location": f"/step-{len(seen)}"})

    _mock_http(monkeypatch, respond)
    result = await check_site("main", "https://example.test/", 1)
    assert len(seen) == 4
    assert result.failure == "重定向超过 3 次"


@pytest.mark.asyncio
@pytest.mark.parametrize("tls", [False, True])
async def test_https_safe_failure_messages(monkeypatch, tls: bool) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if tls:
            raise httpx.ConnectError("test-internal-detail") from ssl.SSLError("test-internal-detail")
        raise httpx.ReadTimeout("test-internal-detail")

    _mock_http(monkeypatch, respond)
    result = await check_site("main", "https://example.test/", 1)
    assert result.http_status is None
    assert result.latency_ms is None
    assert result.failure == ("HTTPS 证书或握手校验失败" if tls else "HTTP 请求超时")
