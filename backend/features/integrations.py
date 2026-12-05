from __future__ import annotations

import hmac
from ipaddress import IPv6Address, ip_address
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from backend.core.plugin_base import PLUGIN_API_VERSION
from backend.core.schema import ModuleCategory, ModuleStatus


READ_API_VERSION = 1


class IntegrationCapabilities(BaseModel):
    api_version: int
    plugin_api_version: int
    categories: list[ModuleCategory]
    snapshot: str
    history: str


class ExportedMetric(BaseModel):
    key: str
    numeric_value: float | None
    status: ModuleStatus


class ExportedModule(BaseModel):
    module_id: str
    category: ModuleCategory
    status: ModuleStatus
    updated_at: int
    parent_server_id: str | None = None
    metrics: list[ExportedMetric]


class IntegrationSnapshot(BaseModel):
    modules: list[ExportedModule]


class ExportedHistoryPoint(BaseModel):
    recorded_at: int
    numeric_value: float | None
    status: ModuleStatus
    break_before: bool = False


class IntegrationHistory(BaseModel):
    module_id: str
    metric_key: str
    points: list[ExportedHistoryPoint]
    sample_count: int | None = None


def _is_loopback(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _exported_metrics(modules: list[dict[str, Any]]) -> dict[str, frozenset[str]]:
    available: dict[str, frozenset[str]] = {}
    seen: set[str] = set()
    for item in modules:
        if not isinstance(item, dict) or not item.get("enabled", True):
            continue
        module_id = item.get("module_id")
        if not isinstance(module_id, str) or not module_id:
            continue
        if module_id in seen:
            available.pop(module_id, None)
            continue
        seen.add(module_id)
        keys = item.get("export_metric_keys")
        if isinstance(keys, list) and all(isinstance(key, str) and key.strip() == key and key for key in keys):
            if keys:
                available[module_id] = frozenset(keys)
    return available


def create_integration_router(
    host: str, token: str, local_token: str, modules: list[dict[str, Any]],
) -> APIRouter | None:
    token_bytes = token.encode()
    if not token or hmac.compare_digest(token_bytes, local_token.encode()):
        return None
    if host != "localhost" and not _is_loopback(host):
        return None

    allowed_metrics = _exported_metrics(modules)
    bearer = HTTPBearer(auto_error=False)

    def authorize_read(
        request: Request, response: Response,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> None:
        if request.client is None or not _is_loopback(request.client.host):
            raise HTTPException(status_code=403, detail="Loopback client required")
        if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), token_bytes):
            raise HTTPException(
                status_code=401, detail="Valid read token required", headers={"WWW-Authenticate": "Bearer"},
            )
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(prefix="/api/v1/integrations", dependencies=[Depends(authorize_read)])

    @router.get("/capabilities", response_model=IntegrationCapabilities)
    async def get_capabilities() -> dict[str, Any]:
        return {
            "api_version": READ_API_VERSION,
            "plugin_api_version": PLUGIN_API_VERSION,
            "categories": [category.value for category in ModuleCategory],
            "snapshot": "/api/v1/integrations/snapshot",
            "history": "/api/v1/integrations/history/{module_id}",
        }

    @router.get("/snapshot", response_model=IntegrationSnapshot, response_model_exclude_unset=True)
    async def get_snapshot(request: Request) -> dict[str, Any]:
        # The desktop snapshot includes labels, actions and diagnostic text. Export only the read DTO.
        snapshots = request.app.state.scheduler.get_snapshots(include_collection=False)
        return {
            "modules": [
                {
                    "module_id": snapshot.module_id,
                    "category": snapshot.category,
                    "status": snapshot.status,
                    "updated_at": snapshot.updated_at,
                    **({"parent_server_id": snapshot.parent_server_id} if snapshot.parent_server_id else {}),
                    "metrics": [
                        {"key": metric.key, "numeric_value": metric.numeric_value, "status": metric.status}
                        for metric in snapshot.detail.metrics if metric.key in allowed_metrics[snapshot.module_id]
                    ],
                }
                for snapshot in snapshots if snapshot.module_id in allowed_metrics
            ],
        }

    @router.get("/history/{module_id}", response_model=IntegrationHistory, response_model_exclude_unset=True)
    async def get_history(
        request: Request,
        module_id: str,
        metric_key: str,
        hours: Annotated[int, Query(ge=1, le=720)] = 24,
        max_points: Annotated[int | None, Query(ge=4, le=4096)] = None,
    ) -> dict[str, Any]:
        if metric_key not in allowed_metrics.get(module_id, ()):
            raise HTTPException(status_code=404, detail="Metric not available for export")
        scheduler = request.app.state.scheduler
        storage = request.app.state.storage
        if max_points is None:
            points = await storage.query_history(module_id=module_id, metric_key=metric_key, hours=hours)
            history = {"points": points}
        else:
            state = scheduler.get_state(module_id)
            max_gap = state.plugin.poll_interval_sec * 2 if state else None
            history = await storage.query_plot_history(module_id, [metric_key], hours, max_points, max_gap=max_gap)
        return {"module_id": module_id, "metric_key": metric_key, **history}

    return router
