from __future__ import annotations

import math
import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.schema import (
    AlertLevel, MetricItem, ModuleAction, ModuleCategory, ModuleDetail, ModuleSnapshot, ModuleStatus, ModuleSummary,
)
from backend.plugins.server_site_check import check_site


def _display_url(url: str) -> str:
    """Do not include authentication material, query strings or fragments in snapshots."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return ""
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    except ValueError:
        return ""


class HttpsProbePlugin(BaseMonitorPlugin):
    """Independent, header-only HTTPS probe with the same rules as a legacy nested site."""

    plugin_type = "https_probe"

    def __init__(self, module_id: str, name: str, config: dict[str, Any], secret_store: Any):
        super().__init__(module_id, name, config, secret_store)
        params = config.get("params") or {}
        self.url = str(params.get("url", "")).strip()
        self.legacy_site_id = str(params.get("legacy_site_id", "")).strip().lower()
        if self.legacy_site_id and not re.fullmatch(r"[a-z0-9_-]+", self.legacy_site_id):
            raise ValueError("Invalid legacy site ID")
        self.probe_timeout = float(params.get("timeout_sec", max(1, self.timeout_sec - 1)))
        if not math.isfinite(self.probe_timeout) or not 0 < self.probe_timeout < self.timeout_sec:
            raise ValueError("HTTPS probe timeout must be less than the module timeout")

    async def poll(self) -> dict:
        now = int(time.time())
        check = await check_site(self.legacy_site_id or self.module_id, self.url, self.probe_timeout)
        status = ModuleStatus.WARN if check.failure else ModuleStatus.OK
        fingerprint = None
        if check.failure:
            fingerprint = f"site_{self.legacy_site_id}_failed" if self.legacy_site_id else "https_probe_failed"
        latency = f"{check.latency_ms:.1f} ms" if check.latency_ms is not None else "—"
        code = str(check.http_status) if check.http_status is not None else "—"
        result = check.failure or "可访问"
        return ModuleSnapshot(
            module_id=self.module_id, category=ModuleCategory.WEBSITE, name=self.name,
            status=status, updated_at=now, poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="HTTPS", badge_value=code, sub_text=latency if not check.failure else result,
                alert_level=AlertLevel.WARN if check.failure else AlertLevel.OK,
                alert_msg=check.failure, alert_fingerprint=fingerprint,
            ),
            detail=ModuleDetail(
                metrics=[
                    MetricItem(key="result", label="访问状态", value=result, numeric_value=int(not check.failure), status=status),
                    MetricItem(key="http_status", label="HTTP 状态码", value=f"HTTP {code}" if check.http_status is not None else code,
                               numeric_value=check.http_status, status=status),
                    MetricItem(key="response_ms", label="响应耗时", value=latency, numeric_value=check.latency_ms, unit="ms", status=status),
                ],
                chart_series_keys=["response_ms"], raw_error=check.failure,
                site_check={
                    "url": _display_url(self.url), "status": status, "result_key": "result",
                    "http_status_key": "http_status", "latency_key": "response_ms",
                },
            ),
            actions=[ModuleAction(id="force_poll", label="立即刷新"), ModuleAction(id="mute_1h", label="静音 1 小时")],
        ).model_dump(mode="json")
