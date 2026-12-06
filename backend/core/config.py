from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import time
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Any

import yaml


DEFAULT_APP_CONFIG: dict[str, Any] = {
    "server": {
        "host": "127.0.0.1",
        "port": 18776,
    },
    "ui": {
        "dashboard_hotkey": "Ctrl+Alt+M",
    },
    "storage": {
        "sqlite_path": "data/monitor.db",
        "retention_days": 30,
    },
    "alerting": {
        "cooldown_sec": 900,
        "desktop_notify": True,
        "webhooks": [],
        "daily_report": {"enabled": False, "send_time": "22:00"},
    },
}

DEFAULT_MODULES_CONFIG: dict[str, Any] = {
    "modules": [
        {
            "module_id": "mock_server_01",
            "type": "mock",
            "category": "server",
            "name": "演示数据 · 服务器",
            "enabled": True,
            "poll_interval_sec": 5,
            "timeout_sec": 3,
            "params": {"initial_status": "ok", "host": "127.0.0.1"},
        },
        {
            "module_id": "mock_website_01",
            "type": "mock",
            "category": "website",
            "name": "演示数据 · 网站",
            "enabled": True,
            "poll_interval_sec": 6,
            "timeout_sec": 3,
            "params": {"initial_status": "ok", "url": "https://example.invalid"},
        },
        {
            "module_id": "mock_agency_01",
            "type": "mock",
            "category": "agency",
            "name": "演示数据 · 经营看板",
            "enabled": True,
            "poll_interval_sec": 8,
            "timeout_sec": 4,
            "params": {
                "initial_status": "ok",
                "balance": 3420.5,
                "orders_today": 37,
                "pending_tickets": 1,
            },
        },
    ]
}


@dataclass
class WebhookConfig:
    name: str = "default_webhook"
    enabled: bool = False
    url: str = ""
    template: str = "generic"
    timeout_sec: float = 5.0


@dataclass
class DailyReportConfig:
    enabled: bool = False
    send_time: time = time(22, 0)
    comparison_tolerance_minutes: int = 10


@dataclass
class AlertingConfig:
    cooldown_sec: int = 900
    desktop_notify: bool = True
    webhooks: list[WebhookConfig] = field(default_factory=list)
    daily_report: DailyReportConfig = field(default_factory=DailyReportConfig)


@dataclass
class AppConfig:
    host: str = "127.0.0.1"
    port: int = 18776
    dashboard_hotkey: str = "Ctrl+Alt+M"
    sqlite_path: str = "data/monitor.db"
    retention_days: int = 30
    alerting: AlertingConfig = field(default_factory=AlertingConfig)
    modules: list[dict[str, Any]] = field(default_factory=list)
    base_dir: Path = field(default_factory=lambda: Path.cwd())
    config_dir: Path | None = None


def get_project_root() -> Path:
    """获取运行根目录（优先使用 MONITOR_BASE_DIR，PyInstaller 冻结模式回退当前工作目录）。"""
    env_base = os.environ.get("MONITOR_BASE_DIR", "").strip()
    if env_base:
        return Path(env_base)
    if getattr(sys, "frozen", False):
        return Path.cwd()
    return Path(__file__).resolve().parents[2]


def _ensure_config_file(config_dir: Path, filename: str, example_filename: str) -> Path | None:
    """确保配置文件存在；缺失时尝试从当前目录或 MONITOR_EXAMPLE_CONFIG_DIR 的 *.example.yaml 初始化，已有文件绝不覆盖。"""
    config_dir.mkdir(parents=True, exist_ok=True)
    target = config_dir / filename
    if target.exists():
        return target

    candidates = [config_dir / example_filename]
    example_dir_env = os.environ.get("MONITOR_EXAMPLE_CONFIG_DIR", "").strip()
    if example_dir_env:
        candidates.append(Path(example_dir_env) / example_filename)

    for example in candidates:
        if example.exists():
            shutil.copy2(example, target)
            return target
    return None


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def is_loopback_ip(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _local_server_host(value: Any) -> str:
    host = value.strip() if isinstance(value, str) else ""
    if host.lower() == "localhost" or ("%" not in host and is_loopback_ip(host)):
        return "127.0.0.1"
    raise ValueError("app.yaml 的 server.host 必须是本机回环地址，请设置为 127.0.0.1。")


def load_app_config(config_dir: Path | None = None, base_dir: Path | None = None) -> AppConfig:
    """加载全局与模块配置，缺失时自动从示例模板初始化或安全回退默认值。"""
    root = base_dir or get_project_root()
    cfg_dir = config_dir or Path(os.environ.get("MONITOR_CONFIG_DIR", str(root / "config")))

    app_file = _ensure_config_file(cfg_dir, "app.yaml", "app.example.yaml")
    app_data = dict(DEFAULT_APP_CONFIG)
    if app_file and app_file.exists():
        loaded = yaml.safe_load(app_file.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            app_data = _deep_merge(app_data, loaded)

    modules_file = _ensure_config_file(cfg_dir, "modules.yaml", "modules.example.yaml")
    modules_data = dict(DEFAULT_MODULES_CONFIG)
    if modules_file and modules_file.exists():
        loaded_mod = yaml.safe_load(modules_file.read_text(encoding="utf-8")) or {}
        if isinstance(loaded_mod, dict) and isinstance(loaded_mod.get("modules"), list):
            modules_data = loaded_mod

    server_cfg = app_data.get("server") or {}
    ui_cfg = app_data.get("ui") or {}
    storage_cfg = app_data.get("storage") or {}
    alert_cfg = app_data.get("alerting") or {}

    webhooks: list[WebhookConfig] = []
    for raw_wh in alert_cfg.get("webhooks") or []:
        if isinstance(raw_wh, dict):
            webhooks.append(
                WebhookConfig(
                    name=str(raw_wh.get("name", "webhook")),
                    enabled=bool(raw_wh.get("enabled", False)),
                    url=str(raw_wh.get("url", "")).strip(),
                    template=str(raw_wh.get("template", "generic")).strip() or "generic",
                    timeout_sec=float(raw_wh.get("timeout_sec", 5.0)),
                )
            )

    report_cfg = alert_cfg.get("daily_report", DEFAULT_APP_CONFIG["alerting"]["daily_report"])
    if not isinstance(report_cfg, dict) or type(report_cfg.get("enabled")) is not bool:
        raise ValueError("alerting.daily_report.enabled must be a boolean")
    report_time = report_cfg.get("send_time")
    try:
        if not isinstance(report_time, str) or len(report_time) != 5 or report_time[2] != ":":
            raise ValueError
        send_time = time.fromisoformat(report_time)
    except ValueError:
        raise ValueError("alerting.daily_report.send_time must use HH:MM format") from None
    tolerance = report_cfg.get("comparison_tolerance_minutes", 10)
    if type(tolerance) is not int or not 0 <= tolerance <= 1440:
        raise ValueError("alerting.daily_report.comparison_tolerance_minutes must be 0–1440")
    alerting = AlertingConfig(
        cooldown_sec=int(alert_cfg.get("cooldown_sec", 900)),
        desktop_notify=bool(alert_cfg.get("desktop_notify", True)),
        webhooks=webhooks,
        daily_report=DailyReportConfig(report_cfg["enabled"], send_time, tolerance),
    )

    port_env = os.environ.get("MONITOR_PORT")
    port = int(port_env) if port_env else int(server_cfg.get("port", 18776))

    raw_ret = storage_cfg.get("retention_days", 30)
    if isinstance(raw_ret, bool) or not isinstance(raw_ret, int) or raw_ret < 1:
        raise ValueError(f"Invalid storage.retention_days: {raw_ret!r} (must be integer >= 1)")

    return AppConfig(
        host=_local_server_host(server_cfg.get("host", "127.0.0.1")),
        port=port,
        dashboard_hotkey=str(ui_cfg.get("dashboard_hotkey", "Ctrl+Alt+M")),
        sqlite_path=str(storage_cfg.get("sqlite_path", "data/monitor.db")),
        retention_days=raw_ret,
        alerting=alerting,
        modules=list(modules_data.get("modules", [])),
        base_dir=root,
        config_dir=cfg_dir,
    )
