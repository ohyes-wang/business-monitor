from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import signal
import time
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import unquote, urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from backend.core.alert_router import AlertRouter
from backend.core.config import AppConfig, load_app_config
from backend.core.daily_report import DailyReport
from backend.core.notifier import WebhookNotifier
from backend.core.plugin_loader import load_enabled_plugins
from backend.core.scheduler import MonitorScheduler
from backend.core.schema import ActionRequest, MuteRequest
from backend.core.secret_store import SecretStore, SystemMasterKeyProvider
from backend.core.storage import AsyncStorage
from backend.core.ws_hub import ChannelName, WebSocketHub
from backend.features.integrations import create_integration_router
from backend.features.setup import BUILTINS, create_setup_router, external_plugin_dir
from backend.features.demo_history import add_demo_history, has_demo_history
from backend.features.pricing.routes import PriceService, create_price_router


def _is_native_health_check(request: Request) -> bool:
    if request.headers.get("x-jkxt-health-check") != "1":
        return False
    if any(name == "origin" or name.startswith("sec-fetch-") for name in request.headers):
        return False
    try:
        hostname = urlsplit("//" + request.headers.get("host", "")).hostname
        return hostname == "localhost" or (hostname is not None and ip_address(hostname).is_loopback)
    except ValueError:
        return False


class UiStatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hud_x: Optional[int] = None
    hud_y: Optional[int] = None


class _RedactQueryToken(logging.Filter):
    _query_param = re.compile(r"([?&])([^&=\s\"']+)=([^&\s\"']*)")

    @classmethod
    def _redact(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        return cls._query_param.sub(
            lambda match: f"{match[1]}{match[2]}=[REDACTED]" if unquote(match[2]).lower() == "token" else match[0],
            value,
        )

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._redact(arg) for arg in record.args)
        return True


class _RedactOutgoingRequests(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg != 'HTTP Request: %s %s "%s %d %s"':
            return True
        if not isinstance(record.args, tuple) or len(record.args) != 5:
            return False
        method, url, protocol, code, _ = record.args
        origin = "[REDACTED]"
        try:
            parsed = urlsplit(str(url))
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                origin = f"{parsed.scheme}://{parsed.netloc.rsplit('@', 1)[-1]}"
        except ValueError:
            pass
        # Signed URLs may hold credentials in any path segment or query field.
        record.msg = 'HTTP Request: %s %s "%s %d"'
        record.args = (method, origin, protocol, code)
        return True


def create_app(
    config: Optional[AppConfig] = None,
    local_token: Optional[str] = None,
    secret_store: Optional[SecretStore] = None,
    base_backoff_sec: float = 2.0,
    max_backoff_sec: float = 60.0,
    cleanup_interval_sec: float = 21600.0,
) -> FastAPI:
    app_config = config or load_app_config()
    token = local_token or os.environ.get("MONITOR_LOCAL_TOKEN") or secrets.token_urlsafe(32)

    db_path = Path(app_config.sqlite_path)
    if not db_path.is_absolute():
        db_path = app_config.base_dir / db_path

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        storage = AsyncStorage(db_path)
        await storage.init()

        ws_hub = WebSocketHub()
        notifier = WebhookNotifier(app_config.alerting.webhooks)
        alert_router = AlertRouter(
            storage=storage,
            notifier=notifier,
            cooldown_sec=app_config.alerting.cooldown_sec,
            desktop_notify=app_config.alerting.desktop_notify,
        )
        secrets_env = os.environ.get("MONITOR_SECRETS_PATH", "").strip()
        secrets_path = Path(secrets_env) if secrets_env else (app_config.base_dir / "data" / "secrets.enc")
        active_secret_store = secret_store or SecretStore(
            store_path=secrets_path,
            key_provider=SystemMasterKeyProvider(),
        )
        plugins_dir = external_plugin_dir(app_config)
        loaded = load_enabled_plugins(app_config.modules, secret_store=active_secret_store,
                                      plugins_dir=plugins_dir if plugins_dir.is_dir() else None)
        for failure in loaded.failures:
            logging.getLogger(__name__).warning("Monitor plugin %s: %s", failure.stage, failure.reason)
        def plugin_features(plugin):
            capabilities = []
            if price_service.available and price_service.supports(plugin):
                capabilities.append("pricing")
            if has_demo_history(plugin):
                capabilities.append("demo-history")
            return capabilities

        scheduler = MonitorScheduler(
            plugins=loaded.plugins,
            load_failures=loaded.failures,
            features_for=plugin_features,
            builtin_plugin_types=set(BUILTINS),
            storage=storage,
            ws_hub=ws_hub,
            alert_router=alert_router,
            secret_store=active_secret_store,
            base_backoff_sec=base_backoff_sec,
            max_backoff_sec=max_backoff_sec,
        )
        price_service = PriceService(storage, scheduler, app_config.modules)
        await price_service.init()
        daily_report = DailyReport(
            app_config.alerting.daily_report,
            scheduler.configured_ids,
            storage,
            scheduler,
            notifier,
        )

        await storage.cleanup_old_data(app_config.retention_days)
        cleanup_stop = asyncio.Event()

        async def _cleanup_loop() -> None:
            while not cleanup_stop.is_set():
                try:
                    await asyncio.wait_for(cleanup_stop.wait(), timeout=cleanup_interval_sec)
                    break
                except asyncio.TimeoutError:
                    try:
                        await storage.cleanup_old_data(app_config.retention_days)
                        await storage.checkpoint_migrated_fingerprints()
                    except Exception:
                        pass

        cleanup_task = asyncio.create_task(_cleanup_loop(), name="storage-cleanup")

        fastapi_app.state.local_token = token
        fastapi_app.state.storage = storage
        fastapi_app.state.ws_hub = ws_hub
        fastapi_app.state.alert_router = alert_router
        fastapi_app.state.secret_store = active_secret_store
        fastapi_app.state.scheduler = scheduler
        fastapi_app.state.cleanup_task = cleanup_task
        fastapi_app.state.daily_report = daily_report
        fastapi_app.state.price_service = price_service

        # Uvicorn 的 WebSocket 握手日志包含原始查询参数。
        token_filter = _RedactQueryToken()
        access_loggers = [logging.getLogger(name) for name in ("uvicorn.access", "uvicorn.error")]
        outgoing_filter = _RedactOutgoingRequests()
        outgoing_logger = logging.getLogger("httpx")
        for logger in access_loggers:
            logger.addFilter(token_filter)
        outgoing_logger.addFilter(outgoing_filter)
        report_task = None
        try:
            await scheduler.start()
            if app_config.alerting.daily_report.enabled:
                report_task = asyncio.create_task(daily_report.run_schedule(), name="daily-report")
            yield
        finally:
            if report_task is not None:
                report_task.cancel()
                await asyncio.gather(report_task, return_exceptions=True)
            cleanup_stop.set()
            cleanup_task.cancel()
            await asyncio.gather(cleanup_task, return_exceptions=True)
            await scheduler.stop()
            await storage.close()
            for logger in access_loggers:
                logger.removeFilter(token_filter)
            outgoing_logger.removeFilter(outgoing_filter)

    app = FastAPI(title="Modular Business Monitor Backend", version="0.1.2", lifespan=lifespan)
    app.state.config = app_config

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # 严禁在 422 回显请求体原文，防止 Cookie/Token 凭据泄露
        sanitized_errors = [
            {
                "loc": err.get("loc"),
                "msg": err.get("msg"),
                "type": err.get("type"),
            }
            for err in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": sanitized_errors})
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://tauri.localhost",
            "https://tauri.localhost",
            "tauri://localhost",
            "http://localhost:1420",
            "http://127.0.0.1:1420",
        ],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Local-Token"],
    )

    def verify_local_token(x_local_token: Optional[str] = Header(default=None)) -> None:
        expected = app.state.local_token
        if not x_local_token or not secrets.compare_digest(x_local_token, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing X-Local-Token",
            )

    app.include_router(create_price_router(verify_local_token))
    app.include_router(create_setup_router(app_config, verify_local_token))
    integration_router = create_integration_router(
        app_config.host, os.environ.get("MONITOR_READ_TOKEN", "").strip(), token, app_config.modules,
    )
    if integration_router is not None:
        app.include_router(integration_router)

    @app.get("/health")
    async def health(request: Request) -> JSONResponse:
        payload = {"status": "ok"}
        instance = os.environ.get("JKXT_BACKEND_INSTANCE")
        if instance and _is_native_health_check(request):
            payload["instance"] = instance
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/snapshot", dependencies=[Depends(verify_local_token)])
    async def get_snapshot(view: str = Query(default="detail", pattern="^(summary|detail)$")) -> dict[str, Any]:
        scheduler: MonitorScheduler = app.state.scheduler
        snapshots = scheduler.get_snapshots(include_collection=view == "detail")
        global_stats = scheduler.compute_global_stats()
        if view == "summary":
            modules_data = [s.to_summary().model_dump(mode="json") for s in snapshots]
        else:
            modules_data = [s.model_dump(mode="json") for s in snapshots]
        return {
            "modules": modules_data,
            "global_stats": global_stats.to_payload(detail=view == "detail"),
        }

    @app.get("/api/v1/history/{module_id}", dependencies=[Depends(verify_local_token)])
    async def get_history(
        module_id: str,
        metric_key: str = Query(...),
        hours: int = Query(default=24, ge=1, le=720),
        max_points: int | None = Query(default=None, ge=4, le=4096),
        sum_key: list[str] = Query(default=[], max_length=8),
        counter_policy: Literal["cumulative", "monthly", "monthly-net"] | None = None,
    ) -> dict[str, Any]:
        storage: AsyncStorage = app.state.storage
        scheduler: MonitorScheduler = app.state.scheduler
        history_module, history_key = scheduler.history_target(module_id, metric_key)
        if max_points is not None:
            targets = [scheduler.history_target(module_id, key) for key in dict.fromkeys([metric_key, *sum_key])]
            if any(owner != history_module for owner, _ in targets):
                raise HTTPException(status_code=422, detail="合计趋势需要属于同一采集模块")
            keys = list(dict.fromkeys(key for _, key in targets))
            state = scheduler.get_state(history_module)
            gap = state.plugin.poll_interval_sec * 2 if state else None
            result = await storage.query_plot_history(history_module, keys, hours, max_points, counter_policy, gap)
            return {"module_id": module_id, "metric_key": metric_key, **result}
        if sum_key or counter_policy:
            raise HTTPException(status_code=422, detail="合计或日净增绘图需要指定 max_points")
        points = await storage.query_history(module_id=history_module, metric_key=history_key, hours=hours)
        state = scheduler.get_state(history_module)
        if hours == 24 and state and state.snapshot and has_demo_history(state.plugin):
            metric = next((m for m in state.snapshot.detail.metrics if m.key == history_key), None)
            if metric:
                points = add_demo_history(points, metric, int(time.time()))
        return {"module_id": module_id, "metric_key": metric_key, "points": points}

    @app.post("/api/v1/modules/{module_id}/action", dependencies=[Depends(verify_local_token)])
    async def post_module_action(module_id: str, req: ActionRequest) -> dict[str, Any]:
        scheduler: MonitorScheduler = app.state.scheduler
        result = await scheduler.execute_action(module_id, req.action_id, req.payload)
        if not result.get("ok") and "Unknown module_id" in str(result.get("message", "")):
            raise HTTPException(status_code=404, detail=result["message"])
        return result

    @app.get("/api/v1/alerts", dependencies=[Depends(verify_local_token)])
    async def get_alerts(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        storage: AsyncStorage = app.state.storage
        alerts = await storage.list_alerts(limit=limit)
        return {"alerts": [a.model_dump(mode="json") for a in alerts]}

    @app.get("/api/v1/incidents", dependencies=[Depends(verify_local_token)])
    async def get_incidents(limit: int = Query(default=100, ge=1, le=500), visible_only: bool = False) -> dict[str, Any]:
        storage: AsyncStorage = app.state.storage
        if visible_only:
            incidents, cleared_through_id = await storage.list_visible_incidents(limit=limit)
            return {
                "incidents": [incident.model_dump(mode="json") for incident in incidents],
                "cleared_through_id": cleared_through_id,
            }
        incidents = await storage.list_incidents(limit=limit)
        return {"incidents": [incident.model_dump(mode="json") for incident in incidents]}

    @app.post("/api/v1/incidents/clear", dependencies=[Depends(verify_local_token)])
    async def clear_incidents() -> dict[str, int]:
        storage: AsyncStorage = app.state.storage
        ws_hub: WebSocketHub = app.state.ws_hub
        cleared_through_id = await storage.clear_incident_center()
        await ws_hub.broadcast_incidents_cleared(cleared_through_id)
        return {"cleared_through_id": cleared_through_id}

    @app.get("/api/v1/incidents/{module_id}/timeline", dependencies=[Depends(verify_local_token)])
    async def get_incident_timeline(module_id: str, hours: int = Query(default=24, ge=1, le=720)) -> dict[str, Any]:
        end = int(time.time())
        start = end - hours * 3600
        intervals = await app.state.storage.incident_intervals(module_id, start, end)
        return {"start_at": start, "end_at": end, "intervals": intervals}

    @app.post("/api/v1/alerts/{alert_id}/ack", dependencies=[Depends(verify_local_token)])
    async def ack_alert(alert_id: int) -> dict[str, Any]:
        storage: AsyncStorage = app.state.storage
        acked = await storage.ack_alert(alert_id)
        return {"ok": acked, "alert_id": alert_id}

    @app.post("/api/v1/system/mute", dependencies=[Depends(verify_local_token)])
    async def system_mute(req: MuteRequest) -> dict[str, Any]:
        scheduler: MonitorScheduler = app.state.scheduler
        muted_until = await scheduler.set_global_mute(req.duration_sec)
        return {"ok": True, "global_muted_until": muted_until}

    @app.post("/api/v1/system/poll-all", dependencies=[Depends(verify_local_token)])
    async def system_poll_all() -> dict[str, Any]:
        scheduler: MonitorScheduler = app.state.scheduler
        await scheduler.trigger_poll_all()
        return {"ok": True}

    @app.post("/api/v1/system/daily-report/preview", dependencies=[Depends(verify_local_token)])
    async def preview_daily_report() -> dict[str, Any]:
        report: DailyReport = app.state.daily_report
        return await report.preview()

    @app.post("/api/v1/system/daily-report/send", dependencies=[Depends(verify_local_token)])
    async def send_daily_report() -> dict[str, Any]:
        report: DailyReport = app.state.daily_report
        return await report.send()

    @app.get("/api/v1/ui/state", dependencies=[Depends(verify_local_token)])
    async def get_ui_state() -> dict[str, Optional[int]]:
        storage: AsyncStorage = app.state.storage
        raw = await storage.get_kv("ui_hud_pos")
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {
                        "hud_x": parsed.get("hud_x"),
                        "hud_y": parsed.get("hud_y"),
                    }
            except ValueError:
                pass
        return {"hud_x": None, "hud_y": None}

    @app.put("/api/v1/ui/state", dependencies=[Depends(verify_local_token)])
    async def put_ui_state(req: UiStatePayload) -> dict[str, Any]:
        storage: AsyncStorage = app.state.storage
        payload = {"hud_x": req.hud_x, "hud_y": req.hud_y}
        await storage.set_kv("ui_hud_pos", json.dumps(payload))
        return {"ok": True, **payload}

    @app.post("/api/v1/system/shutdown", dependencies=[Depends(verify_local_token)])
    async def system_shutdown() -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, lambda: signal.raise_signal(signal.SIGTERM))
        return {"ok": True}

    @app.get("/api/v1/debug/ws-stats", dependencies=[Depends(verify_local_token)])
    async def get_ws_stats() -> dict[str, int]:
        ws_hub: WebSocketHub = app.state.ws_hub
        return ws_hub.get_channel_counts()

    @app.websocket("/ws")
    async def websocket_endpoint(
        websocket: WebSocket,
        channel: str = Query(default="summary"),
        token_param: Optional[str] = Query(default=None, alias="token"),
    ) -> None:
        expected = app.state.local_token
        if not token_param or not secrets.compare_digest(token_param, expected):
            await websocket.close(code=4001, reason="Unauthorized")
            return
        if channel not in ("summary", "detail"):
            await websocket.close(code=4002, reason="Invalid channel")
            return

        ch: ChannelName = channel  # type: ignore[assignment]
        ws_hub: WebSocketHub = app.state.ws_hub
        scheduler: MonitorScheduler = app.state.scheduler
        await ws_hub.connect(websocket, ch)

        try:
            snapshots = scheduler.get_snapshots(include_collection=ch == "detail")
            global_stats = scheduler.compute_global_stats()
            modules_payload = (
                [s.to_summary().model_dump(mode="json") for s in snapshots]
                if ch == "summary"
                else [s.model_dump(mode="json") for s in snapshots]
            )
            initial = {
                "type": "initial_snapshot",
                "modules": modules_payload,
                "global_stats": global_stats.to_payload(detail=ch == "detail"),
            }
            if ch == "detail":
                initial["active_collections"] = scheduler.get_active_collections()
            ws_hub.send_to(websocket, ch, initial)
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    ws_hub.send_to(websocket, ch, {"type": "pong"})
        except WebSocketDisconnect:
            pass
        finally:
            await ws_hub.disconnect(websocket, ch)

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    cfg = load_app_config()
    uvicorn.run("backend.main:app", host=cfg.host, port=cfg.port, reload=False)
