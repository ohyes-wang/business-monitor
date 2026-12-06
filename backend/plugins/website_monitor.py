from __future__ import annotations

import asyncio
import math
import ssl
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx

from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.redaction import public_yaml_headers
from backend.core.schema import (
    ActionInputType,
    AlertLevel,
    MetricItem,
    ModuleAction,
    ModuleCategory,
    ModuleDetail,
    ModuleSnapshot,
    ModuleStatus,
    ModuleSummary,
    module_status_severity,
)


@dataclass
class SslCheckResult:
    status: ModuleStatus
    days_left: Optional[int]
    fingerprint: Optional[str]
    message: Optional[str]
    raw_error: Optional[str]


class WebsiteMonitorPlugin(BaseMonitorPlugin):
    """Phase 2 网站存活、防假活关键词校验与 SSL 证书监控插件。"""

    plugin_type = "website"

    def __init__(self, module_id: str, name: str, config: Dict[str, Any], secret_store: Any):
        super().__init__(module_id, name, config, secret_store)
        params = config.get("params", {}) or {}
        self.url: str = str(params.get("url", "")).strip()
        raw_expected = params.get("expected_status", [200])
        if isinstance(raw_expected, int):
            self.expected_status: list[int] = [raw_expected]
        else:
            self.expected_status = [int(x) for x in (raw_expected or [200])]
        self.keyword: str = str(params.get("keyword", "") or "")
        self.follow_redirects: bool = bool(params.get("follow_redirects", True))
        self.max_redirects: int = max(0, int(params.get("max_redirects", 5)))
        self.check_ssl: bool = bool(params.get("check_ssl", True))
        self.ssl_warn_days: int = int(params.get("ssl_warn_days", 14))
        self.ssl_error_days: int = int(params.get("ssl_error_days", 3))
        self.ssl_timeout_sec: float = float(params.get("ssl_timeout_sec", 5.0))
        self.headers = public_yaml_headers(params.get("headers") or {}, params.get("secret_headers"))

    async def _get_site(self, client: httpx.AsyncClient) -> httpx.Response:
        response = await client.get(self.url, headers=self.headers)
        redirects = 0
        while self.follow_redirects and (target := response.next_request) is not None:
            if redirects >= self.max_redirects:
                raise httpx.TooManyRedirects("Redirect limit reached", request=target)
            origin = response.request.url
            destination = target.url
            if (origin.scheme, origin.host, origin.port) != (destination.scheme, destination.host, destination.port):
                # 跨源时从客户端默认值新建请求，自定义头不会随之后的跳转恢复。
                target = client.build_request("GET", destination)
            response = await client.send(target)
            redirects += 1
        return response

    async def poll(self) -> Dict[str, Any]:
        now = int(time.time())
        if not self.url:
            return self._build_error_snapshot(
                now=now,
                http_code=0,
                latency_ms=0.0,
                ssl_result=None,
                fingerprint="config_invalid",
                alert_msg="未配置监控 URL",
                raw_error="Missing required params.url",
            )

        parsed = urlparse(self.url)
        is_https = parsed.scheme.lower() == "https"

        http_status_code = 0
        latency_ms = 0.0
        http_status = ModuleStatus.OK
        http_fingerprint: Optional[str] = None
        http_alert_msg: Optional[str] = None
        http_raw_error: Optional[str] = None

        start_ts = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"},
                follow_redirects=False,
                timeout=self.timeout_sec,
                trust_env=False,
            ) as client:
                resp = await self._get_site(client)
                latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 1)
                http_status_code = resp.status_code

                if http_status_code not in self.expected_status:
                    http_status = ModuleStatus.ERROR
                    http_fingerprint = "status_mismatch"
                    http_alert_msg = f"HTTP 状态码异常: {http_status_code}"
                    http_raw_error = f"Expected status in {self.expected_status}, got {http_status_code}"
                elif self.keyword and self.keyword not in resp.text:
                    http_status = ModuleStatus.ERROR
                    http_fingerprint = "keyword_missing"
                    http_alert_msg = "响应体缺少配置的关键词"
                    http_raw_error = "KeywordMissing"

        except httpx.TimeoutException as exc:
            latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 1)
            http_status = ModuleStatus.ERROR
            http_fingerprint = "http_timeout"
            http_alert_msg = f"HTTP 请求超时（>{self.timeout_sec}s）"
            http_raw_error = type(exc).__name__

        except httpx.TooManyRedirects as exc:
            latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 1)
            http_status = ModuleStatus.ERROR
            http_fingerprint = "too_many_redirects"
            http_alert_msg = f"重定向次数超过上限（>{self.max_redirects}）"
            http_raw_error = type(exc).__name__

        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 1)
            http_status = ModuleStatus.ERROR
            if _is_ssl_related_error(exc):
                http_fingerprint = "ssl_error"
                http_alert_msg = "TLS/SSL 证书校验失败或已过期"
            else:
                http_fingerprint = "http_error"
                http_alert_msg = f"HTTP 连接异常: {type(exc).__name__}"
            http_raw_error = type(exc).__name__

        ssl_result: Optional[SslCheckResult] = None
        if is_https and self.check_ssl and parsed.hostname:
            ssl_port = parsed.port or 443
            ssl_result = await self._inspect_ssl(parsed.hostname, ssl_port)

        # 合并 HTTP 与 SSL 状态，严重级别 error > warn > ok
        overall_status = http_status
        final_fingerprint = http_fingerprint
        final_alert_msg = http_alert_msg
        raw_errors = [x for x in (http_raw_error, ssl_result.raw_error if ssl_result else None) if x]

        if ssl_result is not None:
            if module_status_severity(ssl_result.status) > module_status_severity(overall_status):
                overall_status = ssl_result.status
                final_fingerprint = ssl_result.fingerprint
                final_alert_msg = ssl_result.message
            elif overall_status == ModuleStatus.ERROR and ssl_result.status == ModuleStatus.ERROR:
                if final_alert_msg and ssl_result.message and ssl_result.message not in final_alert_msg:
                    final_alert_msg = f"{final_alert_msg}；{ssl_result.message}"

        alert_level = (
            AlertLevel.OK
            if overall_status == ModuleStatus.OK
            else (AlertLevel.WARN if overall_status == ModuleStatus.WARN else AlertLevel.ERROR)
        )

        badge_value = str(http_status_code) if http_status_code > 0 else "ERR"
        sub_parts = [f"{latency_ms:.0f}ms"]
        if ssl_result is not None:
            if ssl_result.days_left is not None:
                sub_parts.append(f"SSL {ssl_result.days_left}天")
            elif ssl_result.status != ModuleStatus.OK:
                sub_parts.append("SSL异常")

        metrics = [
            MetricItem(
                key="http_status",
                label="HTTP 状态码",
                value=str(http_status_code) if http_status_code > 0 else "异常",
                numeric_value=float(http_status_code) if http_status_code > 0 else 0.0,
                unit="",
                status=http_status,
            ),
            MetricItem(
                key="response_ms",
                label="响应耗时",
                value=f"{latency_ms:.1f} ms",
                numeric_value=latency_ms,
                unit="ms",
                status=http_status,
            ),
        ]
        if ssl_result is not None:
            metrics.append(
                MetricItem(
                    key="ssl_days",
                    label="SSL 剩余天数",
                    value=f"{ssl_result.days_left} 天" if ssl_result.days_left is not None else "检测失败",
                    numeric_value=float(ssl_result.days_left) if ssl_result.days_left is not None else None,
                    unit="天",
                    status=ssl_result.status,
                )
            )

        snapshot = ModuleSnapshot(
            module_id=self.module_id,
            category=ModuleCategory.WEBSITE,
            name=self.name,
            status=overall_status,
            updated_at=now,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="HTTP",
                badge_value=badge_value,
                sub_text=" · ".join(sub_parts),
                alert_level=alert_level,
                alert_msg=final_alert_msg,
                alert_fingerprint=final_fingerprint,
            ),
            detail=ModuleDetail(
                metrics=metrics,
                chart_series_keys=["response_ms"],
                raw_error=" | ".join(raw_errors) if raw_errors else None,
            ),
            actions=[
                ModuleAction(id="force_poll", label="立即刷新", input_type=ActionInputType.NONE),
                ModuleAction(id="mute_1h", label="静音 1 小时", input_type=ActionInputType.NONE),
            ],
        )
        return snapshot.model_dump(mode="json")

    def _build_error_snapshot(
        self,
        now: int,
        http_code: int,
        latency_ms: float,
        ssl_result: Optional[SslCheckResult],
        fingerprint: str,
        alert_msg: str,
        raw_error: str,
    ) -> Dict[str, Any]:
        snap = ModuleSnapshot(
            module_id=self.module_id,
            category=ModuleCategory.WEBSITE,
            name=self.name,
            status=ModuleStatus.ERROR,
            updated_at=now,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="HTTP",
                badge_value=str(http_code) if http_code > 0 else "ERR",
                sub_text=f"{latency_ms:.0f}ms",
                alert_level=AlertLevel.ERROR,
                alert_msg=alert_msg,
                alert_fingerprint=fingerprint,
            ),
            detail=ModuleDetail(
                metrics=[],
                chart_series_keys=["response_ms"],
                raw_error=raw_error,
            ),
            actions=[
                ModuleAction(id="force_poll", label="立即刷新", input_type=ActionInputType.NONE),
                ModuleAction(id="mute_1h", label="静音 1 小时", input_type=ActionInputType.NONE),
            ],
        )
        return snap.model_dump(mode="json")

    async def _inspect_ssl(self, hostname: str, port: int) -> SslCheckResult:
        """独立抓取并解析 SSL 证书（兼容 SNI 与非标准 HTTPS 端口），异常独立捕获。"""
        try:
            cert = await self._fetch_ssl_cert(hostname, port, self.ssl_timeout_sec)
        except asyncio.TimeoutError as exc:
            return SslCheckResult(
                status=ModuleStatus.WARN,
                days_left=None,
                fingerprint="ssl_check_failed",
                message="SSL 证书检查超时",
                raw_error=type(exc).__name__,
            )
        except ssl.SSLCertVerificationError as exc:
            return SslCheckResult(
                status=ModuleStatus.ERROR,
                days_left=None,
                fingerprint="ssl_error",
                message="SSL 证书校验失败",
                raw_error=type(exc).__name__,
            )
        except ssl.SSLError as exc:
            return SslCheckResult(
                status=ModuleStatus.ERROR,
                days_left=None,
                fingerprint="ssl_error",
                message="TLS 握手异常",
                raw_error=type(exc).__name__,
            )
        except Exception as exc:
            return SslCheckResult(
                status=ModuleStatus.WARN,
                days_left=None,
                fingerprint="ssl_check_failed",
                message="SSL 证书读取失败",
                raw_error=type(exc).__name__,
            )

        not_after = cert.get("notAfter") if isinstance(cert, dict) else None
        if not not_after:
            return SslCheckResult(
                status=ModuleStatus.WARN,
                days_left=None,
                fingerprint="ssl_check_failed",
                message="SSL 证书缺少有效期字段",
                raw_error="Certificate missing notAfter field",
            )

        expire_ts = ssl.cert_time_to_seconds(str(not_after))
        days_left = int(math.floor((expire_ts - time.time()) / 86400.0))

        if days_left < self.ssl_error_days:
            msg = (
                f"SSL 证书已过期（{days_left} 天）"
                if days_left < 0
                else f"SSL 证书即将过期（仅剩 {days_left} 天）"
            )
            return SslCheckResult(
                status=ModuleStatus.ERROR,
                days_left=days_left,
                fingerprint="ssl_error",
                message=msg,
                raw_error=f"SSL cert expires at {not_after} ({days_left}d left)",
            )
        if days_left < self.ssl_warn_days:
            return SslCheckResult(
                status=ModuleStatus.WARN,
                days_left=days_left,
                fingerprint="ssl_warn",
                message=f"SSL 证书剩余有效期不足（{days_left} 天）",
                raw_error=None,
            )
        return SslCheckResult(
            status=ModuleStatus.OK,
            days_left=days_left,
            fingerprint=None,
            message=None,
            raw_error=None,
        )

    async def _fetch_ssl_cert(self, hostname: str, port: int, timeout_sec: float) -> Dict[str, Any]:
        """建立支持 SNI 的 TLS 连接并读取对端证书。"""
        ctx = ssl.create_default_context()
        writer = None
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    host=hostname,
                    port=port,
                    ssl=ctx,
                    server_hostname=hostname,
                ),
                timeout=timeout_sec,
            )
            ssl_obj = writer.get_extra_info("ssl_object")
            cert = ssl_obj.getpeercert() if ssl_obj else None
            return cert or {}
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass


def _is_ssl_related_error(exc: Exception) -> bool:
    cur: Optional[BaseException] = exc
    while cur is not None:
        if isinstance(cur, ssl.SSLError):
            return True
        msg = str(cur).lower()
        if "certificate_verify_failed" in msg or "ssl:" in msg or "tls" in msg:
            return True
        cur = cur.__cause__ or cur.__context__
    return False
