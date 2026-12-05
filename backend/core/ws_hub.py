from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal, Optional

from fastapi import WebSocket

from backend.core.schema import AlertEvent, DesktopNotificationEvent, GlobalStats, Incident, ModuleSnapshot

ChannelName = Literal["summary", "detail"]


@dataclass
class _Connection:
    queue: asyncio.Queue[dict[str, Any]]
    writer: asyncio.Task[None] | None = None
    overflow: bool = False


class WebSocketHub:
    """WebSocket 分频道管理器（严格隔离 summary 与 detail 数据）。"""

    def __init__(self, *, queue_size: int = 64, send_timeout: float = 5) -> None:
        self._channels: dict[ChannelName, dict[WebSocket, _Connection]] = {"summary": {}, "detail": {}}
        self._queue_size = queue_size
        self._send_timeout = send_timeout

    async def connect(self, websocket: WebSocket, channel: ChannelName) -> None:
        await websocket.accept()
        peer = _Connection(asyncio.Queue(maxsize=self._queue_size))
        self._channels[channel][websocket] = peer
        peer.writer = asyncio.create_task(self._write_messages(websocket, channel, peer))

    async def _write_messages(self, websocket: WebSocket, channel: ChannelName, peer: _Connection) -> None:
        try:
            while not peer.overflow:
                payload = await peer.queue.get()
                async with asyncio.timeout(self._send_timeout):
                    await websocket.send_json(payload)
        except Exception:
            pass  # Reconnection starts with a fresh snapshot.
        finally:
            self._channels[channel].pop(websocket, None)
        with suppress(Exception):
            async with asyncio.timeout(self._send_timeout):
                await websocket.close(code=1013)

    async def disconnect(self, websocket: WebSocket, channel: ChannelName) -> None:
        peer = self._channels[channel].pop(websocket, None)
        if peer and peer.writer:
            peer.writer.cancel()
            await asyncio.gather(peer.writer, return_exceptions=True)

    def send_to(self, websocket: WebSocket, channel: ChannelName, payload: dict[str, Any]) -> None:
        peer = self._channels[channel].get(websocket)
        if peer and not peer.overflow:
            try:
                peer.queue.put_nowait(payload)
            except asyncio.QueueFull:
                peer.overflow = True

    def get_channel_counts(self) -> dict[str, int]:
        return {
            "summary": len(self._channels["summary"]),
            "detail": len(self._channels["detail"]),
        }

    async def _broadcast_channel(self, channel: ChannelName, payload: dict[str, Any]) -> None:
        for websocket in self._channels[channel]:
            self.send_to(websocket, channel, payload)

    async def broadcast_snapshot(
        self,
        snapshot: ModuleSnapshot,
        global_stats: GlobalStats,
        alert: Optional[AlertEvent] = None,
        *,
        additional_alerts: list[AlertEvent] | None = None,
        incidents: list[Incident] | None = None,
        collection_id: str | None = None,
    ) -> None:
        summary_payload = {
            "type": "snapshot_update",
            "module": snapshot.to_summary().model_dump(mode="json"),
            "global_stats": global_stats.to_payload(detail=False),
        }
        detail_payload: dict[str, Any] = {
            "type": "snapshot_update",
            "module": snapshot.model_dump(mode="json"),
            "global_stats": global_stats.to_payload(detail=True),
        }
        if collection_id is not None:
            detail_payload["collection_id"] = collection_id
        if alert is not None:
            detail_payload["alert"] = alert.model_dump(mode="json")
            if additional_alerts:
                detail_payload["alerts"] = [
                    detail_payload["alert"],
                    *(item.model_dump(mode="json") for item in additional_alerts),
                ]
        if incidents:
            detail_payload["incidents"] = [incident.model_dump(mode="json") for incident in incidents]
            detail_payload["incident_intervals_changed"] = any(
                i.metric_scope_changed or i.occurrences == 1 or i.resolved_at is not None for i in incidents
            )

        await asyncio.gather(
            self._broadcast_channel("summary", summary_payload),
            self._broadcast_channel("detail", detail_payload),
        )

    async def broadcast_collection_started(self, module_id: str, collection_id: str, attempted_at: int) -> None:
        await self._broadcast_channel("detail", {
            "type": "collection_started",
            "module_id": module_id,
            "collection_id": collection_id,
            "attempted_at": attempted_at,
        })

    async def broadcast_incidents_cleared(self, cleared_through_id: int) -> None:
        await self._broadcast_channel("detail", {
            "type": "incidents_cleared",
            "cleared_through_id": cleared_through_id,
        })

    async def broadcast_global_stats(self, global_stats: GlobalStats) -> None:
        summary_payload = {
            "type": "global_stats_update",
            "global_stats": global_stats.to_payload(detail=False),
        }
        detail_payload = {
            "type": "global_stats_update",
            "global_stats": global_stats.to_payload(detail=True),
        }
        await asyncio.gather(
            self._broadcast_channel("summary", summary_payload),
            self._broadcast_channel("detail", detail_payload),
        )

    async def broadcast_desktop_notify(self, notification: DesktopNotificationEvent) -> None:
        """向常驻 summary 频道推送轻量系统桌面通知事件（大屏隐藏时仍可触发）。"""
        payload = {
            "type": "desktop_notify",
            "notification": notification.model_dump(mode="json"),
        }
        await self._broadcast_channel("summary", payload)
