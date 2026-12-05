from __future__ import annotations

import time
from typing import Optional

from backend.core.notifier import WebhookNotifier
from backend.core.schema import (
    AlertEvent,
    AlertLevel,
    DesktopNotificationEvent,
    ModuleSnapshot,
    ModuleStatus,
)
from backend.core.storage import AsyncStorage


class AlertRouter:
    """告警路由器：指纹去重、冷却控制、静音抑制与真实故障恢复通知。"""

    def __init__(
        self,
        storage: AsyncStorage,
        notifier: Optional[WebhookNotifier] = None,
        cooldown_sec: int = 900,
        desktop_notify: bool = True,
    ) -> None:
        self.storage = storage
        self.notifier = notifier
        self.cooldown_sec = max(0, int(cooldown_sec))
        self.desktop_notify = desktop_notify
        # 冷却键为 (module_id, level.value, fingerprint)，确保 warn->error 升级立即通知
        self._cooldown_map: dict[tuple[str, str, str], int] = {}
        # 仅记录此前真实触发过外部告警（非静音）的模块，用于严格控制恢复通知
        self._active_alert_modules: set[str] = set()

    @staticmethod
    def _is_muted(
        now: int,
        module_muted_until: Optional[int],
        global_muted_until: Optional[int],
    ) -> bool:
        if global_muted_until is not None and global_muted_until > now:
            return True
        if module_muted_until is not None and module_muted_until > now:
            return True
        return False

    @staticmethod
    def snapshot_fingerprint(snapshot: ModuleSnapshot) -> str:
        fp = (snapshot.summary.alert_fingerprint or "").strip()
        if fp:
            return fp
        return f"status:{snapshot.status.value}"

    async def evaluate(
        self,
        snapshot: ModuleSnapshot,
        module_muted_until: Optional[int] = None,
        global_muted_until: Optional[int] = None,
        now_ts: Optional[int] = None,
    ) -> tuple[Optional[AlertEvent], Optional[DesktopNotificationEvent]]:
        now = now_ts if now_ts is not None else int(time.time())
        is_muted = self._is_muted(now, module_muted_until, global_muted_until)

        if snapshot.status in (ModuleStatus.WARN, ModuleStatus.ERROR, ModuleStatus.AUTH_EXPIRED):
            level = AlertLevel.WARN if snapshot.status == ModuleStatus.WARN else AlertLevel.ERROR
            fingerprint = self.snapshot_fingerprint(snapshot)
            key = (snapshot.module_id, level.value, fingerprint)

            last_sent = self._cooldown_map.get(key)
            if last_sent is not None and (now - last_sent) < self.cooldown_sec:
                return None, None

            self._cooldown_map[key] = now
            msg = snapshot.summary.alert_msg or f"{snapshot.name} 状态异常 ({snapshot.status.value})"
            alert_event = await self.storage.insert_alert(
                module_id=snapshot.module_id,
                category=snapshot.category,
                level=level,
                fingerprint=fingerprint,
                message=msg,
                created_at=snapshot.updated_at,
            )

            if is_muted:
                return alert_event, None

            self._active_alert_modules.add(snapshot.module_id)
            if self.notifier is not None:
                await self.notifier.send_alert(alert_event, snapshot.name)

            desktop_event = None
            if self.desktop_notify:
                prefix = "预警" if level == AlertLevel.WARN else "故障告警"
                desktop_event = DesktopNotificationEvent(
                    title=f"[{prefix}] {snapshot.name}",
                    body=msg,
                    level=level,
                    module_id=snapshot.module_id,
                    created_at=now,
                )
            return alert_event, desktop_event

        if snapshot.status == ModuleStatus.OK:
            if snapshot.module_id not in self._active_alert_modules:
                return None, None

            self._active_alert_modules.discard(snapshot.module_id)
            for k in [k for k in self._cooldown_map if k[0] == snapshot.module_id]:
                del self._cooldown_map[k]

            if is_muted:
                return None, None

            recovery_msg = f"{snapshot.name} 已恢复正常"
            recovery_event = await self.storage.insert_alert(
                module_id=snapshot.module_id,
                category=snapshot.category,
                level=AlertLevel.OK,
                fingerprint="recovered",
                message=recovery_msg,
                created_at=snapshot.updated_at,
            )

            if self.notifier is not None:
                await self.notifier.send_alert(recovery_event, snapshot.name)

            desktop_event = None
            if self.desktop_notify:
                desktop_event = DesktopNotificationEvent(
                    title=f"[恢复通知] {snapshot.name}",
                    body=recovery_msg,
                    level=AlertLevel.OK,
                    module_id=snapshot.module_id,
                    created_at=now,
                )
            return recovery_event, desktop_event

        return None, None
