from __future__ import annotations

import asyncio
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx


_MAX_REDIRECTS = 3
_REDIRECT_CODES = {301, 302, 303, 307, 308}


@dataclass(frozen=True)
class SiteCheckResult:
    site_id: str
    url: str
    http_status: int | None = None
    latency_ms: float | None = None
    failure: str | None = None


def display_site_url(url: str, *, https_only: bool = False) -> str:
    """Display the site without userinfo, query parameters, or fragments."""
    try:
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.scheme not in ({"https"} if https_only else {"http", "https"}):
            return ""
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    except ValueError:
        return ""


def _origin(url: str) -> tuple[str, int] | None:
    """允许配置的站点及其 www 别名，保持 HTTPS 和端口。"""
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return None
        port = parsed.port if parsed.port is not None else 443
        return (parsed.hostname.lower().removeprefix("www."), port) if port > 0 else None
    except ValueError:
        return None


def _tls_failure(exc: httpx.HTTPError) -> bool:
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, ssl.SSLError):
            return True
        current = current.__cause__
    return any(marker in str(exc).upper() for marker in ("CERTIFICATE_VERIFY_FAILED", "[SSL]", "TLSV1_ALERT"))


async def _check_headers(
    client: httpx.AsyncClient,
    site_id: str,
    url: str,
    initial_origin: tuple[str, int],
) -> SiteCheckResult:
    current = url
    start = time.perf_counter()
    for hop in range(_MAX_REDIRECTS + 1):
        async with client.stream("GET", current) as response:
            status = response.status_code
            latency = round((time.perf_counter() - start) * 1000, 1)
            location = response.headers.get("location")
        if 200 <= status < 300:
            return SiteCheckResult(site_id, url, status, latency)
        if status not in _REDIRECT_CODES:
            return SiteCheckResult(site_id, url, status, latency, f"HTTP {status}")
        if not location:
            return SiteCheckResult(site_id, url, status, latency, "重定向缺少目标网址")
        if hop == _MAX_REDIRECTS:
            return SiteCheckResult(site_id, url, status, latency, "重定向超过 3 次")
        try:
            target = urljoin(current, location)
        except ValueError:
            return SiteCheckResult(site_id, url, status, latency, "重定向目标网址无效")
        if _origin(target) != initial_origin:
            return SiteCheckResult(site_id, url, status, latency, "重定向超出本站 HTTPS 范围")
        current = target
    raise AssertionError("Unreachable HTTPS redirect state")


async def check_site(site_id: str, url: str, timeout_sec: float) -> SiteCheckResult:
    initial_origin = _origin(url)
    if initial_origin is None:
        return SiteCheckResult(site_id, url, failure="站点 HTTPS 配置无效")

    try:
        async with asyncio.timeout(timeout_sec):
            async with httpx.AsyncClient(
                follow_redirects=False, trust_env=False, timeout=timeout_sec,
            ) as client:
                return await _check_headers(client, site_id, url, initial_origin)
    except (TimeoutError, httpx.TimeoutException):
        return SiteCheckResult(site_id, url, failure="HTTP 请求超时")
    except httpx.HTTPError as exc:
        label = "HTTPS 证书或握手校验失败" if _tls_failure(exc) else "HTTPS 连接失败"
        return SiteCheckResult(site_id, url, failure=label)
    except (httpx.InvalidURL, ValueError):
        return SiteCheckResult(site_id, url, failure="站点 HTTPS 网址无效")
