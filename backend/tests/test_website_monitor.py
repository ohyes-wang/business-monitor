from __future__ import annotations

import asyncio
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict

import httpx
import pytest

from backend.plugins.website_monitor import WebsiteMonitorPlugin


class _MockSiteHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/ok":
            body = "<html><body>服务运行中 - 监控正常</body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/fake":
            body = "<html><body>系统维护页面</body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/err502":
            body = b"Bad Gateway"
            self.send_response(502)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/slow":
            time.sleep(0.5)
            body = b"slow ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/redirect-ok":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
        elif self.path == "/redirect-loop":
            self.send_response(302)
            self.send_header("Location", "/redirect-loop")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def local_http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockSiteHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def _make_website_plugin(url: str, **params: Any) -> WebsiteMonitorPlugin:
    timeout_sec = params.pop("timeout_sec", 2)
    cfg: Dict[str, Any] = {
        "category": "website",
        "poll_interval_sec": 30,
        "timeout_sec": timeout_sec,
        "params": {
            "url": url,
            **params,
        },
    }
    return WebsiteMonitorPlugin("site_test", "测试站点", cfg, secret_store=None)


@pytest.mark.asyncio
async def test_website_200_keyword_match_and_missing(local_http_server: str) -> None:
    p_ok = _make_website_plugin(f"{local_http_server}/ok", expected_status=[200], keyword="监控正常")
    snap_ok = await p_ok.poll()
    assert snap_ok["status"] == "ok"
    assert snap_ok["summary"]["badge_value"] == "200"
    assert snap_ok["summary"]["alert_fingerprint"] is None

    p_fake = _make_website_plugin(f"{local_http_server}/fake", expected_status=[200], keyword="监控正常")
    snap_fake = await p_fake.poll()
    assert snap_fake["status"] == "error"
    assert snap_fake["summary"]["alert_fingerprint"] == "keyword_missing"


@pytest.mark.asyncio
async def test_website_502_and_timeout_and_redirects(local_http_server: str) -> None:
    p_502 = _make_website_plugin(f"{local_http_server}/err502", expected_status=[200])
    snap_502 = await p_502.poll()
    assert snap_502["status"] == "error"
    assert snap_502["summary"]["alert_fingerprint"] == "status_mismatch"

    p_slow = _make_website_plugin(f"{local_http_server}/slow", timeout_sec=0.15)
    p_slow.timeout_sec = 0.15  # type: ignore[assignment]
    snap_slow = await p_slow.poll()
    assert snap_slow["status"] == "error"
    assert snap_slow["summary"]["alert_fingerprint"] == "http_timeout"

    # follow_redirects=False 时不跟随跳转
    p_no_redir = _make_website_plugin(
        f"{local_http_server}/redirect-ok", expected_status=[200], follow_redirects=False
    )
    snap_no_redir = await p_no_redir.poll()
    assert snap_no_redir["status"] == "error"
    assert snap_no_redir["summary"]["badge_value"] == "302"

    # 限制跳转次数防止死循环
    p_loop = _make_website_plugin(
        f"{local_http_server}/redirect-loop", follow_redirects=True, max_redirects=3
    )
    snap_loop = await p_loop.poll()
    assert snap_loop["status"] == "error"
    assert snap_loop["summary"]["alert_fingerprint"] == "too_many_redirects"


@pytest.mark.asyncio
async def test_ssl_expiry_boundaries_and_sni_nonstandard_port(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    class _FakeResp:
        status_code = 200
        text = "ok"

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, headers: Any = None) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    def _cert_with_days(days: float) -> Dict[str, Any]:
        ts = time.time() + days * 86400.0
        gmt = time.strftime("%b %d %H:%M:%S %Y GMT", time.gmtime(ts))
        return {"notAfter": gmt}

    captured: list[tuple[str, int]] = []

    p = _make_website_plugin(
        "https://custom-sni.example.com:8443/health",
        ssl_warn_days=14,
        ssl_error_days=3,
        check_ssl=True,
    )

    # 30 天 -> ok，并验证 SNI host 与非标准端口 8443
    async def _fetch_30(host: str, port: int, timeout: float) -> Dict[str, Any]:
        captured.append((host, port))
        return _cert_with_days(30.5)

    p._fetch_ssl_cert = _fetch_30  # type: ignore[method-assign]
    snap_30 = await p.poll()
    assert captured == [("custom-sni.example.com", 8443)]
    assert snap_30["status"] == "ok"

    # 13 天 -> warn
    async def _fetch_13(host: str, port: int, timeout: float) -> Dict[str, Any]:
        return _cert_with_days(13.2)

    p._fetch_ssl_cert = _fetch_13  # type: ignore[method-assign]
    snap_13 = await p.poll()
    assert snap_13["status"] == "warn"
    assert snap_13["summary"]["alert_fingerprint"] == "ssl_warn"

    # 2 天 -> error
    async def _fetch_2(host: str, port: int, timeout: float) -> Dict[str, Any]:
        return _cert_with_days(2.2)

    p._fetch_ssl_cert = _fetch_2  # type: ignore[method-assign]
    snap_2 = await p.poll()
    assert snap_2["status"] == "error"
    assert snap_2["summary"]["alert_fingerprint"] == "ssl_error"

    # 已过期 (-2 天) -> error
    async def _fetch_expired(host: str, port: int, timeout: float) -> Dict[str, Any]:
        return _cert_with_days(-2.0)

    p._fetch_ssl_cert = _fetch_expired  # type: ignore[method-assign]
    snap_exp = await p.poll()
    assert snap_exp["status"] == "error"
    assert snap_exp["summary"]["alert_fingerprint"] == "ssl_error"


@pytest.mark.asyncio
async def test_ssl_failure_isolated_from_main_http_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    class _FakeResp:
        status_code = 200
        text = "ok"

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, headers: Any = None) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    p = _make_website_plugin("https://example.com/health", check_ssl=True)

    async def _ssl_timeout(host: str, port: int, timeout: float) -> Dict[str, Any]:
        raise asyncio.TimeoutError()

    p._fetch_ssl_cert = _ssl_timeout  # type: ignore[method-assign]
    snap_to = await p.poll()
    assert snap_to["status"] == "warn"
    assert snap_to["summary"]["badge_value"] == "200"
    assert snap_to["summary"]["alert_fingerprint"] == "ssl_check_failed"

    async def _ssl_verify_fail(host: str, port: int, timeout: float) -> Dict[str, Any]:
        raise ssl.SSLCertVerificationError("certificate has expired")

    p._fetch_ssl_cert = _ssl_verify_fail  # type: ignore[method-assign]
    snap_vf = await p.poll()
    assert snap_vf["status"] == "error"
    assert snap_vf["summary"]["badge_value"] == "200"
    assert snap_vf["summary"]["alert_fingerprint"] == "ssl_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "fingerprint"), [
    (httpx.ReadTimeout, "http_timeout"),
    (httpx.TooManyRedirects, "too_many_redirects"),
    (httpx.ConnectError, "http_error"),
])
async def test_http_error_details_never_repeat_authenticated_request_data(monkeypatch, failure, fingerprint):
    url_secret = "website-url-credential-canary"
    header_secret = "website-header-credential-canary"
    url = f"https://example.invalid/monitor?signature={url_secret}"

    def fail(request: httpx.Request) -> httpx.Response:
        assert url_secret in str(request.url)
        assert request.headers["Authorization"] == header_secret
        raise failure(f"request to {request.url} with {request.headers['Authorization']}", request=request)

    native_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        assert kwargs.get("trust_env") is False
        return native_client(*args, **kwargs, transport=httpx.MockTransport(fail))

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    plugin = _make_website_plugin(url, headers={"Authorization": header_secret}, check_ssl=False)
    snapshot = await plugin.poll()
    assert snapshot["summary"]["alert_fingerprint"] == fingerprint
    assert snapshot["detail"]["raw_error"] == failure.__name__
    assert url_secret not in str(snapshot)
    assert header_secret not in str(snapshot)
