from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from backend.core.plugin_base import ActionPreparationError, AgencyAuthExpiredError, BaseMonitorPlugin
from backend.core.scheduler import MonitorScheduler
from backend.core.secret_store import SecretStoreError
from backend.core.storage import AsyncStorage

from .catalog import PriceCapture, PriceGroup, align_legacy_group, build_price_overview, empty_price_overview_index
from .errors import PricePromotionUnavailable
from .providers import PRICE_PROVIDERS, PriceProvider
from .repository import PriceRepository


logger = logging.getLogger(__name__)
_BASELINES = Path(__file__).with_name("baselines")
_UNAVAILABLE_MESSAGE = "价格功能暂时无法读取本地存储，请稍后重试。"


class PriceService:
    def __init__(
        self, storage: AsyncStorage, scheduler: MonitorScheduler, module_configs: list[dict[str, Any]],
        providers: Mapping[str, PriceProvider] = PRICE_PROVIDERS,
    ):
        self.scheduler = scheduler
        self.module_configs = module_configs
        self.providers = providers
        self.repository = PriceRepository(storage, providers)
        self.available = False
        self._baselines: dict[str, tuple[str, PriceCapture]] = {}

    async def init(self) -> None:
        try:
            await self.repository.init()
        except (sqlite3.Error, RuntimeError):
            logger.warning("Price repository is unavailable")
            return
        self.available = True

    def supports(self, plugin: BaseMonitorPlugin) -> bool:
        provider = self.providers.get(plugin.plugin_type)
        if provider is None:
            return False
        try:
            return provider.supports(plugin)
        except Exception:
            logger.warning("Price capability check failed for module %s", plugin.module_id)
            return False

    def _require_available(self) -> None:
        if not self.available:
            raise HTTPException(status_code=503, detail=_UNAVAILABLE_MESSAGE)

    def _supported_module(self, module_id: str) -> BaseMonitorPlugin | None:
        state = self.scheduler.get_state(module_id)
        return state.plugin if state is not None and self.supports(state.plugin) else None

    def _module(self, module_id: str, expected_source: str | None = None) -> tuple[BaseMonitorPlugin, PriceProvider]:
        self._require_available()
        plugin = self._supported_module(module_id)
        if plugin is None or (expected_source is not None and plugin.plugin_type != expected_source):
            expected = self.providers.get(expected_source) if expected_source else None
            label = expected.label if expected and expected.legacy_site_prefix else ""
            raise HTTPException(status_code=404, detail=f"该模块未启用{label}套餐价格采集。")
        return plugin, self.providers[plugin.plugin_type]

    @staticmethod
    def _identity(plugin: BaseMonitorPlugin) -> dict[str, str]:
        return {"module_id": plugin.module_id, "name": plugin.name, "source": plugin.plugin_type}

    def _baseline(self, source: str, provider: PriceProvider, identified: dict[str, PriceGroup] | None = None) -> dict | None:
        if provider.baseline_file is None:
            return None
        if source not in self._baselines:
            document = json.loads((_BASELINES / provider.baseline_file).read_text(encoding="utf-8"))
            if provider.secondary_baseline_file is not None:
                document["l2tp"] = json.loads(
                    (_BASELINES / provider.secondary_baseline_file).read_text(encoding="utf-8")
                )
            # The built-in baseline includes a date instead of a collection timestamp.
            capture = provider.normalize(source, {**document, "collected_at": 1})
            self._baselines[source] = document["captured_on"], capture
        captured_on, capture = self._baselines[source]
        groups = {key: align_legacy_group(group, identified[key]) if identified and key in identified else group
                  for key, group in capture.groups.items()}
        overview = build_price_overview(provider.roles_for_group, groups, capture.unavailable_group_ids,
                                        empty_price_overview_index(), None, {}, include_rate=True)
        return {"captured_on": captured_on, "groups": overview["groups"]}

    async def read_catalog(self, module_id: str) -> dict:
        plugin, provider = self._module(module_id)
        try:
            latest = await self.repository.read_price_overview(module_id, plugin.plugin_type, include_rate=True)
            identified = None
            if provider.adopted_plan_ids and any(plan["id"] for group in latest["groups"] for plan in group["plans"]):
                identified = await self.repository.first_identified_groups(module_id, plugin.plugin_type)
            baseline = self._baseline(plugin.plugin_type, provider, identified)
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError):
            raise HTTPException(status_code=503, detail="套餐价格暂时无法读取，请稍后重试。") from None
        return {
            **self._identity(plugin),
            "baseline": baseline,
            "latest": latest,
            "promotion_name": provider.promotion_name,
        }

    async def collect(self, module_id: str, expected_source: str | None = None) -> dict:
        plugin, provider = self._module(module_id, expected_source)
        try:
            payload = await provider.collect(plugin)
        except ActionPreparationError:
            label = provider.label if provider.legacy_site_prefix else ""
            raise HTTPException(status_code=409, detail=f"{label}套餐价格正在采集。") from None
        except (AgencyAuthExpiredError, SecretStoreError):
            raise HTTPException(status_code=403, detail=f"{provider.label}登录态不可用，请重新登录或更新 Token。") from None
        except PricePromotionUnavailable as exc:
            raise HTTPException(status_code=422, detail=provider.promotion_unavailable(exc)) from None
        except Exception:
            raise HTTPException(status_code=502, detail=f"{provider.label}价格暂时无法读取，请稍后重试。") from None
        try:
            await self.repository.record_price_capture(module_id, plugin.plugin_type, payload)
        except (sqlite3.Error, KeyError, TypeError, ValueError, OverflowError):
            logger.warning("Could not save price capture for %s", module_id)
            raise HTTPException(status_code=503, detail="保存采价历史失败，请稍后重试。") from None
        return payload

    async def list_history(self, module_id: str, *, limit: int, before_id: int | None, changed_only: bool) -> dict:
        plugin, _ = self._module(module_id)
        try:
            return await self.repository.list_price_captures(
                module_id, plugin.plugin_type, limit=limit, before_id=before_id, changed_only=changed_only,
            )
        except (sqlite3.Error, ValueError):
            raise HTTPException(status_code=503, detail="采价历史暂时无法读取，请稍后重试。") from None

    async def overview(self) -> dict:
        self._require_available()
        modules = []
        store_failures = 0
        for module in self.module_configs:
            if not isinstance(module, dict) or not module.get("enabled", True):
                continue
            plugin = self._supported_module(str(module.get("module_id", "")))
            if plugin is None:
                continue
            try:
                overview = await self.repository.read_price_overview(plugin.module_id, plugin.plugin_type)
                status = "empty" if overview["collected_at"] is None else "saved"
            except (sqlite3.Error, RuntimeError, KeyError, TypeError, ValueError, AttributeError) as exc:
                if isinstance(exc, (sqlite3.Error, RuntimeError)):
                    store_failures += 1
                logger.warning("Could not read price overview for %s", plugin.module_id)
                overview = {"collected_at": None, "last_change": None, "groups": []}
                status = "read_error"
            modules.append({**self._identity(plugin), "read_status": status, **overview})
        if modules and store_failures == len(modules):
            raise HTTPException(status_code=503, detail=_UNAVAILABLE_MESSAGE)
        return {"modules": modules}


def create_price_router(verify_local_token: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1", dependencies=[Depends(verify_local_token)])

    def price_service(request: Request) -> PriceService:
        return request.app.state.price_service

    @router.get("/modules/{module_id}/price-catalog")
    async def read_catalog(module_id: str, response: Response, service: PriceService = Depends(price_service)) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return await service.read_catalog(module_id)

    @router.post("/modules/{module_id}/price-catalog")
    async def collect_catalog(module_id: str, response: Response, service: PriceService = Depends(price_service)) -> dict:
        await service.collect(module_id)
        response.headers["Cache-Control"] = "no-store"
        return await service.read_catalog(module_id)

    @router.get("/modules/{module_id}/price-history")
    async def list_history(
        module_id: str,
        response: Response,
        limit: int = Query(default=20, ge=1, le=50),
        before_id: int | None = Query(default=None, ge=1, le=2**63 - 1),
        changed_only: bool = False,
        service: PriceService = Depends(price_service),
    ) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return await service.list_history(module_id, limit=limit, before_id=before_id, changed_only=changed_only)

    @router.get("/price-overview")
    async def get_overview(response: Response, service: PriceService = Depends(price_service)) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return await service.overview()

    def legacy_route(source: str):
        async def collect_legacy_catalog(module_id: str, service: PriceService = Depends(price_service)) -> dict:
            return await service.collect(module_id, source)
        return collect_legacy_catalog

    for source, provider in PRICE_PROVIDERS.items():
        if provider.legacy_path is not None:
            router.add_api_route(
                f"/modules/{{module_id}}/{provider.legacy_path}", legacy_route(source), methods=["POST"],
            )
    return router
