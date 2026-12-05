from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict

from backend.core.schema import AgencyTrendRole, BusinessMetricRole, ModuleSnapshot


PLUGIN_API_VERSION = 1


class ActionPreparationError(Exception):
    """可直接显示给用户的操作准备错误。"""


class AgencyAuthExpiredError(Exception):
    """代理商登录态失效异常。"""


class BaseMonitorPlugin(ABC):
    """监控插件统一抽象基类。"""

    plugin_type: str
    external_plugin: bool = False
    business_metrics: dict[BusinessMetricRole, str | list[str]] | None = None
    trend_series: dict[AgencyTrendRole, str | list[str]] | None = None

    def __init__(self, module_id: str, name: str, config: Dict[str, Any], secret_store: Any):
        self.module_id = module_id
        self.name = name
        self.config = config
        self.secret_store = secret_store
        self.poll_interval_sec: int = int(config.get("poll_interval_sec", 60))
        self.timeout_sec: int = int(config.get("timeout_sec", 15))

    @abstractmethod
    async def poll(self) -> Dict[str, Any]:
        """执行单次异步采集，返回符合 ModuleSnapshot 结构的字典。"""
        raise NotImplementedError

    def restore_snapshot(self, snapshot: ModuleSnapshot) -> None:
        """Optionally seed a plugin's in-memory display cache from its last local snapshot."""

    async def handle_action(self, action_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """响应前端 actions 按钮指令。"""
        return {"ok": False, "message": f"Unsupported action: {action_id}"}

    async def prepare_action(
        self, action_id: str, payload: Dict[str, Any]
    ) -> tuple[str, Dict[str, Any]]:
        """在采集锁外准备需等待外部交互的操作。"""
        return action_id, payload
