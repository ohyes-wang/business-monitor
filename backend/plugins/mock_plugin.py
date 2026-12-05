from __future__ import annotations

import asyncio
import time
from typing import Any, Dict

from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.schema import (
    ActionInputType,
    AlertLevel,
    ModuleAction,
    ModuleCategory,
    ModuleDetail,
    ModuleSnapshot,
    ModuleStatus,
    ModuleSummary,
    MetricItem,
    SiteCheckDetail,
)


class MockMonitorPlugin(BaseMonitorPlugin):
    """Phase 1 验收用多状态模拟插件（支持 server / website / agency）。"""

    plugin_type = "mock"

    def __init__(self, module_id: str, name: str, config: Dict[str, Any], secret_store: Any):
        super().__init__(module_id, name, config, secret_store)
        params = config.get("params", {}) or {}
        self.category = ModuleCategory(str(config.get("category", "custom")))
        self._demo_for = params.get("demo_for")
        self._status = ModuleStatus(str(params.get("initial_status", "ok")))
        self._balance = float(params.get("balance", 3420.5))
        self._orders_today = int(params.get("orders_today", 37))
        self._pending_tickets = int(params.get("pending_tickets", 1))
        self._next_timeout = False
        self._next_exception = False
        self._tick = 0

    async def poll(self) -> Dict[str, Any]:
        self._tick += 1
        if self._next_timeout:
            self._next_timeout = False
            await asyncio.sleep(self.timeout_sec + 1.5)

        if self._next_exception:
            self._next_exception = False
            raise RuntimeError("Simulated plugin failure for Phase 1 verification")

        now = int(time.time())
        status = self._status
        alert_level = (
            AlertLevel.OK
            if status == ModuleStatus.OK
            else (AlertLevel.WARN if status == ModuleStatus.WARN else AlertLevel.ERROR)
        )

        if self.category == ModuleCategory.SERVER:
            snapshot = self._build_server_snapshot(now, status, alert_level)
        elif self.category == ModuleCategory.WEBSITE:
            snapshot = self._build_website_snapshot(now, status, alert_level)
        elif self._demo_for == "custom":
            snapshot = self._build_custom_snapshot(now, status, alert_level)
        else:
            snapshot = self._build_agency_snapshot(now, status, alert_level)

        if self._demo_for in ("server_node", "server_http"):
            disk = 42.0 + (self._tick % 5) * 0.4
            snapshot.detail.metrics.append(MetricItem(
                key="disk", label="磁盘使用率", value=f"{disk:.1f}%", numeric_value=disk, unit="%",
            ))
            snapshot.detail.chart_series_keys = ["cpu", "memory", "disk", "proxy_latency"]
            if self._demo_for == "server_node":
                snapshot.detail.metrics.append(MetricItem(
                    key="ssh_status", label="SSH 采集状态",
                    value="采集正常" if status == ModuleStatus.OK else "模拟异常", status=status,
                ))
            else:
                snapshot.detail.metrics.append(MetricItem(
                    key="probe_source", label="资源采集方式", value="HTTP 轻探针（演示）", status=status,
                ))
        elif self._demo_for == "https_probe":
            snapshot.detail.site_check = SiteCheckDetail(url="https://example.invalid/", status=status)
            snapshot.detail.metrics.append(MetricItem(
                key="result", label="探测结果", value="可访问" if status == ModuleStatus.OK else "模拟异常",
                status=status,
            ))
        elif self._demo_for == "agency_demo":
            registrations = 18 + self._tick % 4
            snapshot.detail.metrics.append(MetricItem(
                key="new_users_month", label="本月新增用户", value=str(registrations),
                numeric_value=registrations, unit="人",
            ))
        return snapshot.model_dump(mode="json")

    def _common_actions(self) -> list[ModuleAction]:
        actions = [
            ModuleAction(id="force_poll", label="立即刷新", input_type=ActionInputType.NONE),
            ModuleAction(id="set_ok", label="切为正常", input_type=ActionInputType.NONE),
            ModuleAction(id="set_warn", label="模拟预警", input_type=ActionInputType.NONE),
            ModuleAction(id="set_error", label="模拟故障", input_type=ActionInputType.NONE),
            ModuleAction(id="set_auth_expired", label="模拟凭证失效", input_type=ActionInputType.NONE),
            ModuleAction(id="simulate_timeout", label="模拟超时", input_type=ActionInputType.NONE),
            ModuleAction(id="simulate_exception", label="模拟异常", input_type=ActionInputType.NONE),
            ModuleAction(
                id="update_cookie",
                label="更新凭证",
                input_type=ActionInputType.TEXT_SECRET,
                placeholder="输入新 Cookie/Token（不会明文保存或回显）",
            ),
            ModuleAction(id="mute_1h", label="静音 1 小时", input_type=ActionInputType.NONE),
        ]
        return actions

    def _build_server_snapshot(
        self, now: int, status: ModuleStatus, alert_level: AlertLevel
    ) -> ModuleSnapshot:
        cpu = 28.0 + (self._tick % 7) * 2.5 if status == ModuleStatus.OK else (84.5 if status == ModuleStatus.WARN else 99.2)
        mem = 46.0 + (self._tick % 5) * 1.2
        latency = 42 if status == ModuleStatus.OK else (195 if status == ModuleStatus.WARN else 0)
        alert_msg = None
        raw_error = None
        if status == ModuleStatus.WARN:
            alert_msg = f"节点负载偏高（CPU {cpu:.1f}%）"
        elif status == ModuleStatus.ERROR:
            alert_msg = "代理端口拨测失败（模拟故障）"
            raw_error = "SOCKS5 connect timeout (simulated)"
        elif status == ModuleStatus.AUTH_EXPIRED:
            alert_msg = "探针 Token 失效，已暂停轮询"
            raw_error = "HTTP 401: probe token rejected (simulated)"

        return ModuleSnapshot(
            module_id=self.module_id,
            category=self.category,
            name=self.name,
            status=status,
            updated_at=now,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="延迟",
                badge_value=f"{latency}ms" if latency > 0 else "超时",
                sub_text=f"CPU {cpu:.0f}% · 内存 {mem:.0f}%",
                alert_level=alert_level,
                alert_msg=alert_msg,
            ),
            detail=ModuleDetail(
                metrics=[
                    MetricItem(key="cpu", label="CPU 使用率", value=f"{cpu:.1f}%", numeric_value=cpu, unit="%", status=status),
                    MetricItem(key="memory", label="内存使用率", value=f"{mem:.1f}%", numeric_value=mem, unit="%", status=ModuleStatus.OK),
                    MetricItem(key="proxy_latency", label="代理延迟", value=f"{latency} ms", numeric_value=float(latency), unit="ms", status=status),
                ],
                chart_series_keys=["cpu", "proxy_latency"],
                raw_error=raw_error,
            ),
            actions=self._common_actions(),
        )

    def _build_website_snapshot(
        self, now: int, status: ModuleStatus, alert_level: AlertLevel
    ) -> ModuleSnapshot:
        http_code = 200 if status in (ModuleStatus.OK, ModuleStatus.WARN) else 502
        latency = 115 + (self._tick % 6) * 8 if status == ModuleStatus.OK else (680 if status == ModuleStatus.WARN else 3000)
        ssl_days = 48 if status == ModuleStatus.OK else (9 if status == ModuleStatus.WARN else 2)
        alert_msg = None
        raw_error = None
        if status == ModuleStatus.WARN:
            alert_msg = f"SSL 证书仅剩 {ssl_days} 天"
        elif status == ModuleStatus.ERROR:
            alert_msg = "网站返回 502 Bad Gateway（模拟故障）"
            raw_error = "HTTP 502: upstream error (simulated)"
        elif status == ModuleStatus.AUTH_EXPIRED:
            alert_msg = "校验凭证已失效，已暂停轮询"
            raw_error = "HTTP 403: auth expired (simulated)"

        return ModuleSnapshot(
            module_id=self.module_id,
            category=self.category,
            name=self.name,
            status=status,
            updated_at=now,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="HTTP",
                badge_value=str(http_code),
                sub_text=f"{latency}ms · SSL {ssl_days}天",
                alert_level=alert_level,
                alert_msg=alert_msg,
            ),
            detail=ModuleDetail(
                metrics=[
                    MetricItem(key="http_status", label="状态码", value=str(http_code), numeric_value=float(http_code), unit="", status=status),
                    MetricItem(key="response_ms", label="响应耗时", value=f"{latency} ms", numeric_value=float(latency), unit="ms", status=status),
                    MetricItem(key="ssl_days", label="SSL 剩余天数", value=f"{ssl_days} 天", numeric_value=float(ssl_days), unit="天", status=status),
                ],
                chart_series_keys=["response_ms"],
                raw_error=raw_error,
            ),
            actions=self._common_actions(),
        )

    def _build_custom_snapshot(
        self, now: int, status: ModuleStatus, alert_level: AlertLevel
    ) -> ModuleSnapshot:
        queued = 8 + self._tick % 5
        latency = 65 + self._tick % 7 * 6
        success = 99.1 - (self._tick % 4) * 0.2
        return ModuleSnapshot(
            module_id=self.module_id,
            category=self.category,
            name=self.name,
            status=status,
            updated_at=now,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="待处理任务", badge_value=str(queued), alert_level=alert_level,
                alert_msg=None if status == ModuleStatus.OK else "自定义任务积压（模拟异常）",
            ),
            detail=ModuleDetail(
                metrics=[
                    MetricItem(key="queued_tasks", label="待处理任务", value=f"{queued} 项",
                               numeric_value=queued, unit="项", status=status),
                    MetricItem(key="response_ms", label="任务响应耗时", value=f"{latency} ms",
                               numeric_value=latency, unit="ms", status=status),
                    MetricItem(key="success_rate", label="执行成功率", value=f"{success:.1f}%",
                               numeric_value=round(success, 1), unit="%", status=status),
                ],
                chart_series_keys=["queued_tasks", "response_ms", "success_rate"],
            ),
            actions=self._common_actions(),
        )

    def _build_agency_snapshot(
        self, now: int, status: ModuleStatus, alert_level: AlertLevel
    ) -> ModuleSnapshot:
        balance = self._balance if status == ModuleStatus.OK else (180.0 if status == ModuleStatus.WARN else self._balance)
        tickets = self._pending_tickets if status == ModuleStatus.OK else 4
        alert_msg = None
        raw_error = None
        if status == ModuleStatus.WARN:
            alert_msg = f"代理商余额低于预警线（¥{balance:.2f}）"
        elif status == ModuleStatus.ERROR:
            alert_msg = "代理商接口请求失败（模拟故障）"
            raw_error = "HTTP 500: upstream gateway error (simulated)"
        elif status == ModuleStatus.AUTH_EXPIRED:
            alert_msg = "登录态已过期，采集已暂停，请更新凭证"
            raw_error = "HTTP 401: session invalid (simulated)"

        return ModuleSnapshot(
            module_id=self.module_id,
            category=self.category,
            name=self.name,
            status=status,
            updated_at=now,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="余额",
                badge_value=f"¥{balance:.1f}",
                sub_text=f"待处理售后: {tickets}",
                alert_level=alert_level,
                alert_msg=alert_msg,
            ),
            detail=ModuleDetail(
                metrics=[
                    MetricItem(key="balance", label="可用余额", value=f"¥{balance:.2f}", numeric_value=balance, unit="CNY", status=status),
                    MetricItem(key="orders_today", label="今日订单", value=str(self._orders_today), numeric_value=float(self._orders_today), unit="单", status=ModuleStatus.OK),
                    MetricItem(key="pending_tickets", label="待处理售后", value=str(tickets), numeric_value=float(tickets), unit="件", status=ModuleStatus.WARN if tickets > 2 else ModuleStatus.OK),
                ],
                chart_series_keys=["balance", "orders_today"],
                raw_error=raw_error,
            ),
            actions=self._common_actions(),
        )

    async def handle_action(self, action_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if action_id == "set_ok":
            self._status = ModuleStatus.OK
            return {"ok": True, "message": "已切换为正常状态", "resume_polling": True}
        if action_id == "set_warn":
            self._status = ModuleStatus.WARN
            return {"ok": True, "message": "已切换为预警状态", "resume_polling": True}
        if action_id == "set_error":
            self._status = ModuleStatus.ERROR
            return {"ok": True, "message": "已切换为故障状态", "resume_polling": True}
        if action_id == "set_auth_expired":
            self._status = ModuleStatus.AUTH_EXPIRED
            return {"ok": True, "message": "已模拟凭证失效（调度器将立即挂起轮询）"}
        if action_id == "simulate_timeout":
            self._next_timeout = True
            return {"ok": True, "message": "已触发一次模拟超时", "resume_polling": True}
        if action_id == "simulate_exception":
            self._next_exception = True
            return {"ok": True, "message": "已触发一次模拟异常", "resume_polling": True}
        if action_id == "update_cookie":
            secret_val = str(payload.get("value", "")).strip()
            if not secret_val:
                return {"ok": False, "message": "凭证内容不能为空"}
            # Phase 1: 不记录、不回显明文凭据，仅验证后恢复轮询
            self._status = ModuleStatus.OK
            return {"ok": True, "message": "凭证已接收，状态已恢复正常", "resume_polling": True}

        return await super().handle_action(action_id, payload)
