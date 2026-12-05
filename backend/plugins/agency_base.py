from __future__ import annotations

import random
import time
from abc import abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Optional
from urllib.parse import quote, urljoin, urlparse, urlunparse

import httpx

from backend.core.plugin_base import AgencyAuthExpiredError, BaseMonitorPlugin
from backend.core.redaction import sanitize_agency_text
from backend.core.schema import (
    ActionInputType,
    AlertLevel,
    CounterPolicy,
    MetricItem,
    ReportRole,
    ModuleAction,
    ModuleCategory,
    ModuleDetail,
    ModuleSnapshot,
    ModuleStatus,
    ModuleSummary,
)

_FORBIDDEN_YAML_HEADERS = {
    "cookie",
    "set-cookie",
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
    "x-access-token",
    "x-csrf-token",
}


@dataclass
class AgencyPollData:
    balance: float
    orders_today: int
    pending_tickets: int
    extra_metrics: list[MetricItem] = field(default_factory=list)
    chart_series_keys: list[str] = field(default_factory=lambda: ["balance", "orders_today"])


@dataclass
class AgencyMetricsData:
    summary: ModuleSummary
    detail: ModuleDetail
    status: ModuleStatus = ModuleStatus.OK


class BaseAgencyPlugin(BaseMonitorPlugin):
    """Phase 4 代理商后台通用适配基类。"""

    credential_label = "Cookie"
    counter_policies: dict[str, CounterPolicy] = {}
    report_roles: dict[str, ReportRole] = {}

    # 仅供隔离测试代码通过 monkeypatch 注入短轮询周期；普通 YAML 配置无法绕过 180s 安全限制
    _TEST_ALLOW_SHORT_INTERVAL: bool = False

    def __init__(self, module_id: str, name: str, config: Dict[str, Any], secret_store: Any):
        super().__init__(module_id, name, config, secret_store)
        params = config.get("params", {}) or {}
        self.params: dict[str, Any] = dict(params)

        raw_interval = config.get("poll_interval_sec", 180)
        if not self._TEST_ALLOW_SHORT_INTERVAL:
            self.poll_interval_sec = max(180, int(raw_interval))
            self.min_retry_interval_sec: float = float(
                max(180, int(params.get("min_retry_interval_sec", 180)))
            )
            self.jitter_max_sec: float = max(0.0, float(params.get("jitter_max_sec", 15.0)))
        else:
            self.poll_interval_sec = raw_interval
            self.min_retry_interval_sec = float(params.get("min_retry_interval_sec", 0.0))
            self.jitter_max_sec = max(0.0, float(params.get("jitter_max_sec", 0.0)))

        self.balance_warn: float = float(params.get("balance_warn", 500.0))
        self.ticket_warn: int = int(params.get("ticket_warn", 3))

        # 过滤掉 YAML headers 中可能存在的敏感头，强制敏感头走 SecretStore 托管
        self.headers: dict[str, str] = {
            str(k): str(v)
            for k, v in (params.get("headers") or {}).items()
            if str(k).strip().lower() not in _FORBIDDEN_YAML_HEADERS
        }
        # secret_headers 禁止覆盖 Cookie（Cookie 来源锁定为 SecretStore key="cookie"）
        self.secret_header_names: list[str] = [
            str(x).strip()
            for x in (params.get("secret_headers") or [])
            if str(x).strip() and str(x).strip().lower() != "cookie"
        ]
        self.proxy_cfg: dict[str, Any] = dict(params.get("proxy") or {})

        raw_paths = params.get("login_paths") or ["/login", "/signin", "/passport/login", "/auth/login"]
        self.login_paths: list[str] = [
            ("/" + str(x).strip().lstrip("/")).rstrip("/").lower()
            for x in raw_paths
            if str(x).strip()
        ]
        self.auth_error_codes: set[Any] = set(
            params.get("auth_error_codes") or [401, 403, 40101, 10001]
        )

    def next_jitter_delay(self) -> float:
        return random.uniform(0.0, self.jitter_max_sec) if self.jitter_max_sec > 0 else 0.0

    def _collect_secrets(self) -> list[str]:
        if self.secret_store is None:
            return []
        try:
            return list(self.secret_store.list_secret_values(self.module_id))
        except Exception:
            return []

    def sanitize(self, text: str) -> str:
        return sanitize_agency_text(text, self._collect_secrets())

    def _resolve_proxy_url(self) -> Optional[str]:
        if not self.proxy_cfg.get("enabled", False):
            return None

        # 代理敏感凭据与完整带鉴权代理 URL 统一从 SecretStore 解析，忽略 YAML 明文账密
        secret_url = (
            self.secret_store.get_secret(self.module_id, "proxy_url")
            if self.secret_store is not None
            else None
        )
        secret_user = (
            self.secret_store.get_secret(self.module_id, "proxy_username")
            if self.secret_store is not None
            else None
        )
        secret_pwd = (
            self.secret_store.get_secret(self.module_id, "proxy_password")
            if self.secret_store is not None
            else None
        )

        if secret_url:
            raw_url = secret_url.strip()
            if (secret_user or secret_pwd) and "@" not in raw_url:
                parsed = urlparse(raw_url)
                auth = f"{quote(secret_user or '', safe='')}:{quote(secret_pwd or '', safe='')}@"
                netloc = f"{auth}{parsed.hostname}:{parsed.port}" if parsed.port else f"{auth}{parsed.hostname}"
                return urlunparse(parsed._replace(netloc=netloc))
            return raw_url

        protocol = str(self.proxy_cfg.get("protocol", "http")).strip().lower()
        host = str(self.proxy_cfg.get("host", "")).strip()
        port = int(self.proxy_cfg.get("port", 0) or 0)
        if not host or port <= 0:
            return None
        auth = (
            f"{quote(secret_user or '', safe='')}:{quote(secret_pwd or '', safe='')}@"
            if (secret_user or secret_pwd)
            else ""
        )
        return f"{protocol}://{auth}{host}:{port}"

    def _build_request_headers(self, cookie: str) -> dict[str, str]:
        hdrs: dict[str, str] = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            **self.headers,
        }
        if self.secret_store is not None:
            for name in self.secret_header_names:
                if name.lower() == "cookie":
                    continue
                val = self.secret_store.get_secret(self.module_id, f"header:{name}")
                if val:
                    hdrs[name] = val
        # 锁定 Cookie 来源为 SecretStore 中的 cookie，防止被其他头覆盖
        hdrs["Cookie"] = cookie
        return hdrs

    def _build_client(self) -> httpx.AsyncClient:
        proxy_url = self._resolve_proxy_url()
        return httpx.AsyncClient(
            proxy=proxy_url,
            timeout=self.timeout_sec,
            trust_env=False,
            follow_redirects=False,
        )

    def _is_login_path(self, url_str: str) -> bool:
        try:
            path = (urlparse(url_str).path or "").rstrip("/").lower()
        except Exception:
            return False
        if not path:
            return False
        return any(
            path == lp or path.startswith(f"{lp}/") or path.endswith(lp)
            for lp in self.login_paths
        )

    def detect_auth_expired(
        self, resp: httpx.Response, json_data: Any = None
    ) -> Optional[str]:
        """统一识别 HTTP 401/403、重定向登录路径跳转与业务未登录错误码。"""
        if resp.status_code in (401, 403):
            return f"HTTP {resp.status_code}: 登录态已失效，采集已暂停，请更新凭证"

        if 300 <= resp.status_code < 400:
            loc = resp.headers.get("location") or ""
            resolved = urljoin(str(resp.url), loc) if loc else ""
            if resolved and self._is_login_path(resolved):
                return "检测到跳转登录页，登录态已失效，请更新凭证"

        if resp.history and self._is_login_path(str(resp.url)):
            return "请求被重定向至登录页，登录态已失效，请更新凭证"

        if isinstance(json_data, dict):
            code = json_data.get("code")
            if not isinstance(code, bool) and code in self.auth_error_codes:
                return f"业务接口返回未登录状态码 ({code})，登录态已失效，请更新凭证"
            if (
                json_data.get("authenticated") is False
                or json_data.get("logged_in") is False
                or json_data.get("is_login") is False
            ):
                return "业务接口标识未登录，登录态已失效，请更新凭证"
            msg = str(json_data.get("message") or json_data.get("msg") or "").lower()
            if any(
                kw in msg
                for kw in (
                    "未登录",
                    "登录失效",
                    "登录过期",
                    "session expired",
                    "session invalid",
                    "not logged in",
                )
            ):
                return "业务接口提示登录态已失效，请更新凭证"

        return None

    @abstractmethod
    async def fetch_agency_data(
        self, client: httpx.AsyncClient, cookie: str
    ) -> AgencyPollData | AgencyMetricsData:
        """子类实现具体代理商后台数据抓取与解析，登录态失效时抛出 AgencyAuthExpiredError。"""
        raise NotImplementedError

    async def _fetch_poll_data(self, cookie: str | None) -> AgencyPollData | AgencyMetricsData:
        if not cookie:
            label = self.credential_label
            raise AgencyAuthExpiredError(f"尚未配置登录 {label}，采集已暂停，请点击「更新 {label}」录入")
        async with self._build_client() as client:
            return await self.fetch_agency_data(client, cookie)

    def _base_actions(self) -> list[ModuleAction]:
        return [
            ModuleAction(
                id="update_cookie",
                label="更新 Cookie",
                input_type=ActionInputType.TEXT_SECRET,
                placeholder="粘贴最新 Cookie（仅加密保存在本地）",
            ),
            ModuleAction(id="force_poll", label="立即刷新", input_type=ActionInputType.NONE),
            ModuleAction(id="mute_1h", label="静音 1 小时", input_type=ActionInputType.NONE),
        ]

    async def poll(self) -> Dict[str, Any]:
        now = int(time.time())
        if self.secret_store is None:
            return self._build_auth_expired_snapshot(
                now,
                alert_msg="加密凭证库未初始化，采集已暂停",
                raw_error="SecretStore not configured",
            )

        try:
            cookie = self.secret_store.get_secret(self.module_id, "cookie")
        except Exception as exc:
            err = f"加密凭证库读取失败 ({type(exc).__name__})"
            return self._build_error_snapshot(now, "secret_store_error", err, err)

        try:
            data = await self._fetch_poll_data(cookie)
        except AgencyAuthExpiredError as exc:
            msg = self.sanitize(str(exc) or "登录态已过期，采集已暂停，请更新凭证")
            return self._build_auth_expired_snapshot(now, alert_msg=msg, raw_error=msg)
        except httpx.TimeoutException as exc:
            fixed = f"请求代理商后台超时（>{self.timeout_sec}s, {type(exc).__name__}）"
            return self._build_error_snapshot(now, "agency_timeout", "代理商后台请求超时", fixed)
        except Exception as exc:
            # 固定脱敏错误摘要，杜绝将上游异常原文写入 raw_error / alert_msg
            fixed = f"代理商后台接口请求异常 ({type(exc).__name__})"
            return self._build_error_snapshot(now, "agency_error", fixed, fixed)

        if isinstance(data, AgencyPollData):
            data = self._build_overview(data)
        for metric in data.detail.metrics:
            metric.counter_policy = self.counter_policies.get(metric.key, metric.counter_policy)
            metric.report_role = self.report_roles.get(metric.key, metric.report_role)
        snap = ModuleSnapshot(
            module_id=self.module_id,
            category=ModuleCategory.AGENCY,
            name=self.name,
            status=data.status,
            updated_at=now,
            poll_interval_sec=max(1, int(self.poll_interval_sec)),
            summary=data.summary,
            detail=data.detail,
            actions=self._base_actions(),
        )
        return snap.model_dump(mode="json")

    def _build_overview(self, data: AgencyPollData) -> AgencyMetricsData:
        is_balance_warn = data.balance < self.balance_warn
        is_ticket_warn = data.pending_tickets >= self.ticket_warn
        status = ModuleStatus.WARN if (is_balance_warn or is_ticket_warn) else ModuleStatus.OK
        alert_level = AlertLevel.WARN if status == ModuleStatus.WARN else AlertLevel.OK

        warn_msgs: list[str] = []
        fingerprint: Optional[str] = None
        if is_balance_warn:
            warn_msgs.append(f"可用余额偏低（¥{data.balance:.2f} < ¥{self.balance_warn:.2f}）")
            fingerprint = "balance_warn"
        if is_ticket_warn:
            warn_msgs.append(f"待处理售后较多（{data.pending_tickets} 件）")
            fingerprint = fingerprint or "ticket_warn"

        metrics = [
            MetricItem(
                key="balance",
                label="可用余额",
                value=f"¥{data.balance:.2f}",
                numeric_value=round(data.balance, 2),
                unit="CNY",
                status=ModuleStatus.WARN if is_balance_warn else ModuleStatus.OK,
            ),
            MetricItem(
                key="orders_today",
                label="今日订单",
                value=str(data.orders_today),
                numeric_value=float(data.orders_today),
                unit="单",
                status=ModuleStatus.OK,
            ),
            MetricItem(
                key="pending_tickets",
                label="待处理售后",
                value=str(data.pending_tickets),
                numeric_value=float(data.pending_tickets),
                unit="件",
                status=ModuleStatus.WARN if is_ticket_warn else ModuleStatus.OK,
            ),
            *data.extra_metrics,
        ]

        return AgencyMetricsData(
            status=status,
            summary=ModuleSummary(
                badge_label="余额",
                badge_value=f"¥{data.balance:.2f}",
                sub_text=f"今日订单: {data.orders_today} · 待处理售后: {data.pending_tickets}",
                alert_level=alert_level,
                alert_msg="；".join(warn_msgs) if warn_msgs else None,
                alert_fingerprint=fingerprint,
            ),
            detail=ModuleDetail(
                metrics=metrics,
                chart_series_keys=data.chart_series_keys,
                raw_error=None,
            ),
        )

    def _build_auth_expired_snapshot(
        self, now: int, alert_msg: str, raw_error: str
    ) -> Dict[str, Any]:
        snap = ModuleSnapshot(
            module_id=self.module_id,
            category=ModuleCategory.AGENCY,
            name=self.name,
            status=ModuleStatus.AUTH_EXPIRED,
            updated_at=now,
            poll_interval_sec=max(1, int(self.poll_interval_sec)),
            summary=ModuleSummary(
                badge_label="状态",
                badge_value="凭证失效",
                sub_text=f"采集已暂停，等待更新 {self.credential_label}",
                alert_level=AlertLevel.ERROR,
                alert_msg=self.sanitize(alert_msg),
                alert_fingerprint="auth_expired",
            ),
            detail=ModuleDetail(
                metrics=[],
                chart_series_keys=["balance", "orders_today"],
                raw_error=self.sanitize(raw_error),
            ),
            actions=self._base_actions(),
        )
        return snap.model_dump(mode="json")

    def _build_error_snapshot(
        self, now: int, fingerprint: str, alert_msg: str, raw_error: str
    ) -> Dict[str, Any]:
        snap = ModuleSnapshot(
            module_id=self.module_id,
            category=ModuleCategory.AGENCY,
            name=self.name,
            status=ModuleStatus.ERROR,
            updated_at=now,
            poll_interval_sec=max(1, int(self.poll_interval_sec)),
            summary=ModuleSummary(
                badge_label="状态",
                badge_value="异常",
                sub_text="后台请求失败",
                alert_level=AlertLevel.ERROR,
                alert_msg=self.sanitize(alert_msg),
                alert_fingerprint=fingerprint,
            ),
            detail=ModuleDetail(
                metrics=[],
                chart_series_keys=["balance", "orders_today"],
                raw_error=self.sanitize(raw_error),
            ),
            actions=self._base_actions(),
        )
        return snap.model_dump(mode="json")

    async def handle_action(self, action_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if action_id == "update_cookie":
            raw_val = payload.get("value")
            if not isinstance(raw_val, str):
                return {"ok": False, "message": "Cookie 格式无效"}
            cleaned = raw_val.strip()
            if not cleaned:
                return {"ok": False, "message": "Cookie 不能为空"}
            if "\n" in cleaned or "\r" in cleaned:
                return {"ok": False, "message": "Cookie 不能包含内部换行符"}
            if self.secret_store is None:
                return {"ok": False, "message": "加密凭证库未初始化"}

            try:
                self.secret_store.set_secret(self.module_id, "cookie", cleaned)
            except Exception as exc:
                return {"ok": False, "message": f"凭证加密保存失败: {type(exc).__name__}"}

            return {
                "ok": True,
                "verify_once": True,
                "message": "凭证已加密保存，正在执行单次验证...",
            }

        return await super().handle_action(action_id, payload)
