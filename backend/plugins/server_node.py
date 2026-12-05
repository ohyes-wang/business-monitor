from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from backend.core.plugin_base import BaseMonitorPlugin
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
from backend.plugins.server_node_secrets import (
    CREDENTIAL_FIELDS,
    PROBE_TOKEN,
    PROXY_PASSWORD,
    CredentialField,
    clean_secret,
    secret_key,
)
from backend.plugins.server_site_check import SiteCheckResult, check_site
from backend.plugins.server_ssh_probe import SshProbeError, collect_ssh_resources

_CRED_URL_RE = re.compile(r"(?i)\b((?:https?|socks5h?)://)([^:@/\s]+):([^@/\s]+)@")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_SITE_ID_RE = re.compile(r"[a-z0-9_-]+")
_SITE_LABELS = {"main": "主站"}
_LOGGER = logging.getLogger(__name__)
_STORE_ERROR = "server_secret_store_unavailable"


def _display_site_url(url: str) -> str:
    """展示站点地址时剥离认证段、查询参数与片段，防止签名 URL 落入快照。"""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return ""
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    except ValueError:
        return ""


def sanitize_text(text: str, secrets: list[str] | None = None) -> str:
    """脱敏错误摘要与日志中的账号密码及 Bearer Token。"""
    cleaned = _CRED_URL_RE.sub(r"\1***:***@", text)
    cleaned = _BEARER_RE.sub("Bearer ***", cleaned)
    variants = {variant for sec in (secrets or []) if sec for variant in (sec, quote(sec, safe=""))}
    if not variants:
        return cleaned
    pattern = "|".join(re.escape(value) for value in sorted(variants, key=len, reverse=True))
    return re.sub(pattern, "***", cleaned)


@dataclass(frozen=True)
class ResolvedSecret:
    value: str = field(default="", repr=False)
    notice: str | None = None
    error: str | None = None
    fingerprint: str | None = None


@dataclass
class ProbeCheckResult:
    status: ModuleStatus = ModuleStatus.OK
    fingerprint: Optional[str] = None
    alert_msg: Optional[str] = None
    raw_error: Optional[str] = None
    cpu_percent: Optional[float] = None
    mem_percent: Optional[float] = None
    disk_percent: Optional[float] = None
    load_1m: Optional[float] = None
    net_rx_kbps: Optional[float] = None
    net_tx_kbps: Optional[float] = None
    services: dict[str, bool] = field(default_factory=dict)


@dataclass
class TcpCheckResult:
    enabled: bool = False
    status: ModuleStatus = ModuleStatus.OK
    latency_ms: Optional[float] = None
    fingerprint: Optional[str] = None
    alert_msg: Optional[str] = None
    raw_error: Optional[str] = None


@dataclass
class ProxyCheckResult:
    enabled: bool = False
    status: ModuleStatus = ModuleStatus.OK
    latency_ms: Optional[float] = None
    fingerprint: Optional[str] = None
    alert_msg: Optional[str] = None
    raw_error: Optional[str] = None


class ServerNodePlugin(BaseMonitorPlugin):
    """服务器资源采集与可选的网站、TCP 和代理检查。"""

    plugin_type = "server_node"

    def __init__(self, module_id: str, name: str, config: Dict[str, Any], secret_store: Any):
        super().__init__(module_id, name, config, secret_store)
        params = config.get("params", {}) or {}
        self.probe_cfg: dict[str, Any] = dict(params.get("probe") or {})
        self.tcp_cfg: dict[str, Any] = dict(params.get("tcp_check") or {})
        self.proxy_cfg: dict[str, Any] = dict(params.get("proxy_check") or {})
        self.strict_secrets = params.get("strict_secrets", False) is not False
        self._secret_notices: dict[str, str] = {}
        self.uses_ssh = self.probe_cfg.get("source") == "ssh"
        self.ssh_alias = str(self.probe_cfg.get("ssh_alias") or "").strip()
        self.site_checks: dict[str, tuple[str, float | None]] = {}
        sites = params.get("site_checks")
        if isinstance(sites, list):
            for site in sites:
                if not isinstance(site, dict):
                    continue
                site_id = str(site.get("id") or "").strip().lower()
                if _SITE_ID_RE.fullmatch(site_id) and site_id not in self.site_checks:
                    self.site_checks[site_id] = (
                        str(site.get("url") or "").strip(),
                        _to_float(site.get("timeout_sec", 5)),
                    )

    def _secrets(self) -> list[str]:
        items: list[str] = []
        for val in (
            self.probe_cfg.get("token"),
            self.proxy_cfg.get("password"),
            self.proxy_cfg.get("username"),
        ):
            if isinstance(val, str) and val.strip():
                items.extend((val, val.strip()))
        return items

    def _resolve_secret(self, field: CredentialField, config: dict[str, Any], *, required: bool) -> ResolvedSecret:
        def error(message: str, fingerprint: str) -> ResolvedSecret:
            return ResolvedSecret(error=f"{field.label}：{message}", fingerprint=fingerprint)

        try:
            key, explicit = secret_key(config, field)
        except ValueError:
            return error("SecretStore 引用配置无效", "server_secret_config_invalid")

        try:
            stored = self.secret_store.get_secret(self.module_id, key) if self.secret_store is not None else None
        except Exception:
            return error("加密凭证库读取或解密失败", _STORE_ERROR)

        if stored is not None:
            try:
                value = clean_secret(stored)
            except ValueError:
                value = ""
            if not value:
                return error("加密库中的凭据无效，请重新录入", "server_secret_invalid")
            legacy = config.get(field.legacy_key)
            notice = f"{field.label}存在明文残留，已使用加密凭据" if legacy not in (None, "") else None
            return ResolvedSecret(value=value, notice=notice)

        if explicit:
            return error("加密库中未配置该引用，请录入凭据或运行迁移脚本", "server_secret_missing")

        try:
            legacy = clean_secret(config.get(field.legacy_key))
        except ValueError:
            return error("旧明文凭据格式无效，请移除并重新录入", "server_secret_config_invalid")
        if legacy:
            if self.strict_secrets:
                return error("严格模式禁止使用旧明文，请先运行迁移脚本清理配置", "server_secret_plaintext_denied")
            return ResolvedSecret(value=legacy, notice=f"{field.label}正在使用已废弃的明文配置，请运行迁移脚本")
        if required:
            return error("未配置鉴权凭据，请录入加密凭据", "server_secret_missing")
        return ResolvedSecret()

    def _record_secret_notices(self, probe: ResolvedSecret, proxy: ResolvedSecret, secrets: list[str]) -> list[str]:
        notices = []
        for field, resolved in zip(CREDENTIAL_FIELDS, (probe, proxy)):
            if resolved.notice is None:
                self._secret_notices.pop(field.default_key, None)
                continue
            notices.append(resolved.notice)
            if self._secret_notices.get(field.default_key) != resolved.notice:
                _LOGGER.warning("服务器节点 %s 凭据迁移提示：%s", sanitize_text(self.module_id, secrets), resolved.notice)
                self._secret_notices[field.default_key] = resolved.notice
        return notices

    def _actions(self, proxy_enabled: bool) -> list[ModuleAction]:
        actions = [
            ModuleAction(id="force_poll", label="立即刷新", input_type=ActionInputType.NONE),
            ModuleAction(id="mute_1h", label="静音 1 小时", input_type=ActionInputType.NONE),
        ]
        if not self.uses_ssh:
            actions.append(ModuleAction(id="update_probe_token", label="更新探针 Token", input_type=ActionInputType.TEXT_SECRET))
        if proxy_enabled:
            actions.append(ModuleAction(id="update_proxy_password", label="更新代理密码", input_type=ActionInputType.TEXT_SECRET))
        return actions

    async def handle_action(self, action_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if action_id not in {"update_server_credentials", "update_probe_token", "update_proxy_password"}:
            return await super().handle_action(action_id, payload)
        if self.secret_store is None:
            return {"ok": False, "message": "加密凭证库未初始化"}

        updates: dict[str, str] = {}
        for field, config in ((PROBE_TOKEN, self.probe_cfg), (PROXY_PASSWORD, self.proxy_cfg)):
            field_action = f"update_{field.default_key}"
            if action_id not in {"update_server_credentials", field_action}:
                continue
            raw = payload.get("value" if action_id == field_action else field.default_key)
            try:
                value = clean_secret(raw)
                if not value:
                    continue
                key, _ = secret_key(config, field)
            except ValueError:
                return {"ok": False, "message": f"{field.label}或其加密凭据引用格式无效"}
            if key in updates and updates[key] != value:
                return {"ok": False, "message": "探针与代理的凭据引用冲突，请使用不同的键名"}
            updates[key] = value

        if not updates:
            return {"ok": False, "message": "请至少填写一项需要更新的凭据"}
        try:
            self.secret_store.set_secrets(self.module_id, updates)
        except Exception:
            return {"ok": False, "message": "加密凭据保存失败，请检查凭证库与主密钥"}
        # 调度器会在同一模块锁内采集一次，失败仍按原周期重试。
        return {"ok": True, "message": "凭据已加密保存，已重新采集当前节点"}

    async def poll(self) -> Dict[str, Any]:
        now = int(time.time())
        secrets = self._secrets()

        tcp_enabled = bool(self.tcp_cfg.get("enabled", False)) and bool(self.tcp_cfg.get("host"))
        proxy_enabled = bool(self.proxy_cfg.get("enabled", False)) and bool(self.proxy_cfg.get("host"))

        probe_secret = ResolvedSecret() if self.uses_ssh else self._resolve_secret(
            PROBE_TOKEN, self.probe_cfg, required=self.probe_cfg.get("require_auth") is True,
        )
        proxy_required = self.proxy_cfg.get("require_auth", bool(self.proxy_cfg.get("username"))) is True
        proxy_secret = self._resolve_secret(PROXY_PASSWORD, self.proxy_cfg, required=proxy_required) if proxy_enabled else ResolvedSecret()
        secrets.extend((probe_secret.value, proxy_secret.value))
        store_failed = any(resolved.fingerprint == _STORE_ERROR for resolved in (probe_secret, proxy_secret))
        notices = [] if store_failed else self._record_secret_notices(probe_secret, proxy_secret, secrets)
        if store_failed:
            blocked = ResolvedSecret(error="加密凭证库读取或解密失败，已阻止凭据请求", fingerprint=_STORE_ERROR)
            probe_secret = probe_secret if probe_secret.error else blocked
            proxy_secret = proxy_secret if proxy_secret.error else blocked

        probe_task = self._check_ssh_probe() if self.uses_ssh else self._check_probe(probe_secret, secrets)
        tcp_task = self._check_tcp(secrets) if tcp_enabled else _noop_tcp()
        proxy_task = self._check_proxy(proxy_secret, secrets) if proxy_enabled else _noop_proxy()

        probe_res, tcp_res, proxy_res, *site_results = await asyncio.gather(
            probe_task,
            tcp_task,
            proxy_task,
            *(self._check_site(site_id, url, timeout) for site_id, (url, timeout) in self.site_checks.items()),
        )

        issues: list[tuple[ModuleStatus, str, str]] = []
        for item in (probe_res, tcp_res, proxy_res):
            if item.status != ModuleStatus.OK and item.fingerprint and item.alert_msg:
                issues.append((item.status, item.fingerprint, item.alert_msg))
        for site in site_results:
            if site.failure:
                label = _SITE_LABELS.get(site.site_id, site.site_id.upper())
                issues.append((ModuleStatus.WARN, f"site_{site.site_id}_failed", f"{label}检查失败（{site.failure}）"))

        overall_status = ModuleStatus.OK
        final_fingerprint: Optional[str] = None
        final_alert_msg: Optional[str] = None

        if issues:
            issues.sort(key=lambda issue: module_status_severity(issue[0]), reverse=True)
            overall_status = issues[0][0]
            final_fingerprint = issues[0][1]
            same_top = [msg for st, _, msg in issues if st == overall_status]
            final_alert_msg = "；".join(dict.fromkeys(same_top))

        alert_level = (
            AlertLevel.OK
            if overall_status == ModuleStatus.OK
            else (AlertLevel.WARN if overall_status == ModuleStatus.WARN else AlertLevel.ERROR)
        )

        metrics: list[MetricItem] = []
        chart_keys = [
            key for key, value in (("cpu", probe_res.cpu_percent), ("memory", probe_res.mem_percent))
            if self.uses_ssh or value is not None
        ]
        if self.uses_ssh or (site_results and probe_res.disk_percent is not None):
            chart_keys.append("disk")

        if probe_res.cpu_percent is not None:
            cpu_warn = float(self.probe_cfg.get("cpu_warn", 85))
            cpu_st = ModuleStatus.WARN if probe_res.cpu_percent >= cpu_warn else ModuleStatus.OK
            metrics.append(
                MetricItem(
                    key="cpu",
                    label="CPU 使用率",
                    value=f"{probe_res.cpu_percent:.1f}%",
                    numeric_value=probe_res.cpu_percent,
                    unit="%",
                    status=cpu_st,
                )
            )

        if probe_res.mem_percent is not None:
            mem_warn = float(self.probe_cfg.get("mem_warn", 85))
            mem_st = ModuleStatus.WARN if probe_res.mem_percent >= mem_warn else ModuleStatus.OK
            metrics.append(
                MetricItem(
                    key="memory",
                    label="内存使用率",
                    value=f"{probe_res.mem_percent:.1f}%",
                    numeric_value=probe_res.mem_percent,
                    unit="%",
                    status=mem_st,
                )
            )

        if probe_res.disk_percent is not None:
            disk_warn = float(self.probe_cfg.get("disk_warn", 90))
            disk_st = ModuleStatus.WARN if probe_res.disk_percent >= disk_warn else ModuleStatus.OK
            metrics.append(
                MetricItem(
                    key="disk",
                    label="磁盘使用率",
                    value=f"{probe_res.disk_percent:.1f}%",
                    numeric_value=probe_res.disk_percent,
                    unit="%",
                    status=disk_st,
                )
            )

        if probe_res.net_rx_kbps is not None and probe_res.net_tx_kbps is not None:
            metrics.append(
                MetricItem(
                    key="net_rx_kbps",
                    label="下行速率",
                    value=f"{probe_res.net_rx_kbps:.1f} KB/s",
                    numeric_value=probe_res.net_rx_kbps,
                    unit="KB/s",
                    status=ModuleStatus.OK,
                )
            )
            metrics.append(
                MetricItem(
                    key="net_tx_kbps",
                    label="上行速率",
                    value=f"{probe_res.net_tx_kbps:.1f} KB/s",
                    numeric_value=probe_res.net_tx_kbps,
                    unit="KB/s",
                    status=ModuleStatus.OK,
                )
            )

        if probe_res.load_1m is not None:
            metrics.append(
                MetricItem(
                    key="load_1m",
                    label="系统负载 (1m)",
                    value=f"{probe_res.load_1m:.2f}",
                    numeric_value=probe_res.load_1m,
                    unit="",
                    status=ModuleStatus.OK,
                )
            )

        for svc_name, alive in probe_res.services.items():
            svc_name = sanitize_text(svc_name, secrets)
            metrics.append(
                MetricItem(
                    key=f"svc_{svc_name}",
                    label=f"进程 {svc_name}",
                    value="运行中" if alive else "已停止",
                    numeric_value=1.0 if alive else 0.0,
                    unit="",
                    status=ModuleStatus.OK if alive else ModuleStatus.ERROR,
                )
            )

        if tcp_res.enabled:
            metrics.append(
                MetricItem(
                    key="tcp_ms",
                    label="TCP 端口延迟",
                    value=f"{tcp_res.latency_ms:.1f} ms" if tcp_res.latency_ms is not None else "不可达",
                    numeric_value=tcp_res.latency_ms,
                    unit="ms",
                    status=tcp_res.status,
                )
            )
            if not proxy_enabled:
                chart_keys.insert(0, "tcp_ms")

        if proxy_res.enabled:
            metrics.append(
                MetricItem(
                    key="proxy_latency",
                    label="代理出口延迟",
                    value=f"{proxy_res.latency_ms:.1f} ms" if proxy_res.latency_ms is not None else "拨测失败",
                    numeric_value=proxy_res.latency_ms,
                    unit="ms",
                    status=proxy_res.status,
                )
            )
            chart_keys.insert(0, "proxy_latency")

        ssh_failed = probe_res.status == ModuleStatus.ERROR
        if self.uses_ssh:
            metrics.extend([
                MetricItem(key="ssh_alias", label="SSH 别名", value=sanitize_text(self.ssh_alias, secrets) or "—"),
                MetricItem(
                    key="ssh_status",
                    label="SSH 采集状态",
                    value="采集失败" if ssh_failed else "已连接",
                    status=ModuleStatus.ERROR if ssh_failed else ModuleStatus.OK,
                ),
            ])
        for site in site_results:
            label = _SITE_LABELS.get(site.site_id, site.site_id.upper())
            prefix = f"site_{site.site_id}"
            status = ModuleStatus.WARN if site.failure else ModuleStatus.OK
            metrics.extend([
                MetricItem(key=f"{prefix}_url", label=f"{label}地址", value=sanitize_text(_display_site_url(site.url), secrets)),
                MetricItem(
                    key=f"{prefix}_result",
                    label=f"{label}访问状态",
                    value=sanitize_text(site.failure, secrets) if site.failure else "可访问",
                    numeric_value=0 if site.failure else 1,
                    status=status,
                ),
                MetricItem(
                    key=f"{prefix}_http_status",
                    label=f"{label} HTTP 状态",
                    value=f"HTTP {site.http_status}" if site.http_status is not None else "—",
                    numeric_value=site.http_status,
                    status=status,
                ),
                MetricItem(
                    key=f"{prefix}_latency_ms",
                    label=f"{label}访问延迟",
                    value=f"{site.latency_ms:.1f} ms" if site.latency_ms is not None else "—",
                    numeric_value=site.latency_ms,
                    unit="ms",
                    status=status,
                ),
            ])
            chart_keys.append(f"{prefix}_latency_ms")

        if proxy_res.enabled:
            badge_label = "代理延迟"
            badge_value = (
                f"{proxy_res.latency_ms:.0f}ms"
                if proxy_res.latency_ms is not None and proxy_res.status != ModuleStatus.ERROR
                else "失败"
            )
        elif tcp_res.enabled:
            badge_label = "TCP延迟"
            badge_value = (
                f"{tcp_res.latency_ms:.0f}ms"
                if tcp_res.latency_ms is not None and tcp_res.status != ModuleStatus.ERROR
                else "不通"
            )
        else:
            badge_label = "CPU"
            if probe_res.cpu_percent is not None:
                badge_value = f"{probe_res.cpu_percent:.1f}%"
            else:
                badge_value = "—" if self.uses_ssh and not ssh_failed else "失联"

        sub_parts: list[str] = []
        if probe_res.cpu_percent is not None and (proxy_res.enabled or tcp_res.enabled):
            sub_parts.append(f"CPU {probe_res.cpu_percent:.0f}%")
        if probe_res.mem_percent is not None:
            sub_parts.append(f"内存 {probe_res.mem_percent:.0f}%")
        if probe_res.disk_percent is not None:
            sub_parts.append(f"磁盘 {probe_res.disk_percent:.0f}%")
        if not sub_parts:
            if self.uses_ssh:
                sub_parts.append("SSH 资源采集失败" if ssh_failed else "SSH 已连接")
            else:
                sub_parts.append("探针不可达")
        if notices:
            sub_parts.extend(notices)
            metrics.append(MetricItem(
                key="credential_notice", label="凭据迁移提示", value="；".join(notices), status=ModuleStatus.WARN,
            ))

        raw_errors = [
            x for x in (probe_res.raw_error, tcp_res.raw_error, proxy_res.raw_error) if x
        ]
        raw_error_joined = sanitize_text(" | ".join(raw_errors), secrets) if raw_errors else None

        snapshot = ModuleSnapshot(
            module_id=self.module_id,
            category=ModuleCategory.SERVER,
            name=self.name,
            status=overall_status,
            updated_at=now,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label=badge_label,
                badge_value=badge_value,
                sub_text=" · ".join(sub_parts),
                alert_level=alert_level,
                alert_msg=sanitize_text(final_alert_msg, secrets) if final_alert_msg else None,
                alert_fingerprint=final_fingerprint,
            ),
            detail=ModuleDetail(
                metrics=metrics,
                chart_series_keys=chart_keys,
                raw_error=raw_error_joined,
            ),
            actions=self._actions(proxy_enabled),
        )
        return snapshot.model_dump(mode="json")

    async def _check_ssh_probe(self) -> ProbeCheckResult:
        timeout = _to_float(self.probe_cfg.get("timeout_sec", self.timeout_sec))
        if not self.ssh_alias or timeout is None or timeout <= 0:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="ssh_probe_config_invalid",
                alert_msg="SSH 资源采集配置无效",
            )
        try:
            data = await collect_ssh_resources(self.ssh_alias, timeout)
        except SshProbeError as exc:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint=exc.fingerprint,
                alert_msg=exc.message,
                raw_error=exc.message,
            )
        return self._evaluate_probe(data)

    async def _check_site(self, site_id: str, url: str, timeout: float | None) -> SiteCheckResult:
        if not url or timeout is None or timeout <= 0:
            return SiteCheckResult(site_id, url, None, None, "站点配置无效")
        return await check_site(site_id, url, timeout)

    async def _check_probe(self, credential: ResolvedSecret, secrets: list[str]) -> ProbeCheckResult:
        if credential.error:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR, fingerprint=credential.fingerprint,
                alert_msg=credential.error, raw_error=credential.error,
            )
        url = str(self.probe_cfg.get("url", "")).strip()
        if not url:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="probe_config_invalid",
                alert_msg="未配置服务器探针地址",
                raw_error="Missing params.probe.url",
            )

        token = credential.value
        timeout = float(self.probe_cfg.get("timeout_sec", self.timeout_sec))
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                resp = await client.get(url, headers=headers)
        except httpx.TimeoutException as exc:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="probe_unreachable",
                alert_msg=f"轻探针请求超时（>{timeout}s）",
                raw_error=f"Probe timeout: {type(exc).__name__}",
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="probe_unreachable",
                alert_msg="轻探针连接失败",
                raw_error=f"Probe HTTP error: {type(exc).__name__}",
            )

        if resp.status_code in (401, 403):
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="probe_auth_failed",
                alert_msg=f"轻探针鉴权失败（HTTP {resp.status_code}）" if token else "轻探针要求鉴权，请录入探针 Token",
                raw_error=f"Probe auth failed: HTTP {resp.status_code}",
            )
        if resp.status_code != 200:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="probe_unreachable",
                alert_msg=f"轻探针返回异常状态码 {resp.status_code}",
                raw_error=f"Probe unexpected status: {resp.status_code}",
            )

        try:
            data = resp.json()
        except Exception as exc:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="probe_unreachable",
                alert_msg="轻探针响应 JSON 解析失败",
                raw_error=f"Probe invalid JSON: {type(exc).__name__}",
            )

        if not isinstance(data, dict):
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="probe_unreachable",
                alert_msg="轻探针响应 JSON 格式无效",
                raw_error="Probe metrics response is not an object",
            )
        return self._evaluate_probe(data)

    def _evaluate_probe(self, data: dict[str, Any]) -> ProbeCheckResult:
        cpu = _to_float(data.get("cpu_percent"))
        mem = _to_float(data.get("mem_percent"))
        disk = _to_float(data.get("disk_percent"))
        load_1m = _to_float(data.get("load_1m"))
        rx_kbps = _to_float(data.get("net_rx_kbps"))
        tx_kbps = _to_float(data.get("net_tx_kbps"))
        services_raw = data.get("services") or {}
        services = {str(k): bool(v) for k, v in services_raw.items()} if isinstance(services_raw, dict) else {}

        down_services = [k for k, alive in services.items() if not alive]
        if down_services:
            return ProbeCheckResult(
                status=ModuleStatus.ERROR,
                fingerprint="service_down",
                alert_msg=f"守护进程异常停止: {', '.join(down_services)}",
                raw_error=f"Services down: {down_services}",
                cpu_percent=cpu,
                mem_percent=mem,
                disk_percent=disk,
                load_1m=load_1m,
                net_rx_kbps=rx_kbps,
                net_tx_kbps=tx_kbps,
                services=services,
            )

        cpu_warn = float(self.probe_cfg.get("cpu_warn", 85))
        mem_warn = float(self.probe_cfg.get("mem_warn", 85))
        disk_warn = float(self.probe_cfg.get("disk_warn", 90))
        warn_reasons: list[str] = []
        if cpu is not None and cpu >= cpu_warn:
            warn_reasons.append(f"CPU {cpu:.1f}%")
        if mem is not None and mem >= mem_warn:
            warn_reasons.append(f"内存 {mem:.1f}%")
        if disk is not None and disk >= disk_warn:
            warn_reasons.append(f"磁盘 {disk:.1f}%")

        status = ModuleStatus.WARN if warn_reasons else ModuleStatus.OK
        return ProbeCheckResult(
            status=status,
            fingerprint="resource_warn" if warn_reasons else None,
            alert_msg=f"资源使用率偏高（{', '.join(warn_reasons)}）" if warn_reasons else None,
            cpu_percent=cpu,
            mem_percent=mem,
            disk_percent=disk,
            load_1m=load_1m,
            net_rx_kbps=rx_kbps,
            net_tx_kbps=tx_kbps,
            services=services,
        )

    async def _check_tcp(self, secrets: list[str]) -> TcpCheckResult:
        host = str(self.tcp_cfg.get("host", "")).strip()
        port = int(self.tcp_cfg.get("port", 0))
        timeout = float(self.tcp_cfg.get("timeout_sec", 2.0))
        start_ts = time.perf_counter()
        writer = None
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
            latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 1)
            return TcpCheckResult(enabled=True, status=ModuleStatus.OK, latency_ms=latency_ms)
        except asyncio.TimeoutError:
            return TcpCheckResult(
                enabled=True,
                status=ModuleStatus.ERROR,
                fingerprint="tcp_unreachable",
                alert_msg=f"TCP 端口 {port} 连接超时",
                raw_error=f"TCP connect timeout on port {port} (>{timeout}s)",
            )
        except Exception as exc:
            return TcpCheckResult(
                enabled=True,
                status=ModuleStatus.ERROR,
                fingerprint="tcp_unreachable",
                alert_msg=f"TCP 端口 {port} 不可达",
                raw_error=f"TCP error on port {port}: {type(exc).__name__}",
            )
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

    async def _check_proxy(self, credential: ResolvedSecret, secrets: list[str]) -> ProxyCheckResult:
        if credential.error:
            return ProxyCheckResult(
                enabled=True, status=ModuleStatus.ERROR, fingerprint=credential.fingerprint,
                alert_msg=credential.error, raw_error=credential.error,
            )
        protocol = str(self.proxy_cfg.get("protocol", "http")).strip().lower()
        host = str(self.proxy_cfg.get("host", "")).strip()
        port = int(self.proxy_cfg.get("port", 0))
        username = str(self.proxy_cfg.get("username", "") or "").strip()
        password = credential.value
        test_url = str(self.proxy_cfg.get("test_url", "")).strip()
        timeout = float(self.proxy_cfg.get("timeout_sec", 4.0))
        latency_warn_ms = float(self.proxy_cfg.get("latency_warn_ms", 1500.0))

        raw_expected = self.proxy_cfg.get("expected_status", [200, 204])
        expected_status = (
            [raw_expected] if isinstance(raw_expected, int) else [int(x) for x in (raw_expected or [200, 204])]
        )

        if protocol not in ("http", "socks5", "socks5h") or not host or port <= 0 or not test_url:
            return ProxyCheckResult(
                enabled=True,
                status=ModuleStatus.ERROR,
                fingerprint="proxy_failed",
                alert_msg="代理拨测参数配置不完整",
                raw_error="Invalid proxy_check configuration",
            )

        if username or password:
            auth_part = f"{quote(username, safe='')}:{quote(password, safe='')}@"
        else:
            auth_part = ""
        proxy_url = f"{protocol}://{auth_part}{host}:{port}"

        start_ts = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                proxy=proxy_url,
                timeout=timeout,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                resp = await client.get(test_url)
                latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 1)

                if resp.status_code == 407:
                    return ProxyCheckResult(
                        enabled=True,
                        status=ModuleStatus.ERROR,
                        fingerprint="proxy_auth_failed",
                        alert_msg="代理协议鉴权失败（HTTP 407）" if password else "代理要求鉴权，请配置代理账号并录入代理密码（HTTP 407）",
                        raw_error="Proxy authentication required (407)",
                    )
                if resp.status_code not in expected_status:
                    return ProxyCheckResult(
                        enabled=True,
                        status=ModuleStatus.ERROR,
                        latency_ms=latency_ms,
                        fingerprint="proxy_failed",
                        alert_msg=f"代理出口返回异常状态码 {resp.status_code}",
                        raw_error=f"Proxy target returned status {resp.status_code}",
                    )
                if latency_ms >= latency_warn_ms:
                    return ProxyCheckResult(
                        enabled=True,
                        status=ModuleStatus.WARN,
                        latency_ms=latency_ms,
                        fingerprint="proxy_high_latency",
                        alert_msg=f"代理拨测延迟偏高（{latency_ms:.0f}ms）",
                    )
                return ProxyCheckResult(
                    enabled=True,
                    status=ModuleStatus.OK,
                    latency_ms=latency_ms,
                )

        except httpx.TimeoutException as exc:
            return ProxyCheckResult(
                enabled=True,
                status=ModuleStatus.ERROR,
                fingerprint="proxy_timeout",
                alert_msg=f"代理拨测超时（>{timeout}s）",
                raw_error=f"Proxy timeout: {type(exc).__name__}",
            )
        except Exception as exc:
            lower = sanitize_text(f"{type(exc).__name__}: {exc}", secrets).lower()
            if "407" in lower or "auth" in lower or "username" in lower or "password" in lower:
                return ProxyCheckResult(
                    enabled=True,
                    status=ModuleStatus.ERROR,
                    fingerprint="proxy_auth_failed",
                    alert_msg="代理协议鉴权失败" if password else "代理要求鉴权，请配置代理账号并录入代理密码",
                    raw_error=f"Proxy auth failed: {type(exc).__name__}",
                )
            return ProxyCheckResult(
                enabled=True,
                status=ModuleStatus.ERROR,
                fingerprint="proxy_failed",
                alert_msg=f"代理拨测失败: {type(exc).__name__}",
                raw_error=f"Proxy check failed: {type(exc).__name__}",
            )


async def _noop_tcp() -> TcpCheckResult:
    return TcpCheckResult(enabled=False)


async def _noop_proxy() -> ProxyCheckResult:
    return ProxyCheckResult(enabled=False)


def _to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        value = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None
