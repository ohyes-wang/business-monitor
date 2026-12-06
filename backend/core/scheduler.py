from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Optional

from pydantic import BaseModel, Field

from backend.core.alert_router import AlertRouter
from backend.core.business_metrics import AgencyBusinessMetrics, VALID_STATUSES, business_warnings, read_agency_business_metrics
from backend.core.incidents import observe_incidents, unverified_warnings
from backend.core.plugin_base import ActionPreparationError, BaseMonitorPlugin
from backend.core.plugin_fingerprints import alert_key, external_fingerprint
from backend.core.redaction import redact_legacy_website_alert, sanitize_agency_text
from backend.core.schema import (
    ActionInputType,
    AgencyBreakdownItem,
    AlertEvent,
    AlertLevel,
    CollectionDiagnostics,
    CollectionResult,
    DesktopNotificationEvent,
    GlobalStats,
    Incident,
    IncidentObservation,
    ModuleAction,
    ModuleCategory,
    ModuleDetail,
    ModuleSnapshot,
    ModuleStatus,
    ModuleSummary,
)
from backend.core.storage import AsyncStorage
from backend.core.site_coverage import server_site_coverage
from backend.core.ws_hub import WebSocketHub
from backend.plugins.server_site_check import display_site_url

if TYPE_CHECKING:
    from backend.core.plugin_loader import PluginLoadFailure

logger = logging.getLogger(__name__)


class StoredModuleSnapshot(BaseModel):
    plugin_type: str
    snapshot: ModuleSnapshot
    collection: CollectionDiagnostics
    next_poll_at: float | None = Field(default=None, allow_inf_nan=False)
    fail_count: int = Field(default=0, ge=0)
    suspended: bool = False
    incident_fingerprints: set[str] = Field(default_factory=set)


@dataclass
class ModuleRuntimeState:
    plugin: BaseMonitorPlugin
    snapshot: Optional[ModuleSnapshot] = None
    collection: Optional[CollectionDiagnostics] = None
    poll_started_at: Optional[int] = None
    poll_id: str | None = None
    restored: bool = False
    fail_count: int = 0
    suspended: bool = False
    muted_until: Optional[int] = None
    dismissed_alert_key: Optional[str] = None
    incident_fingerprints: set[str] = field(default_factory=set)
    poll_count: int = 0
    last_alert_status: Optional[ModuleStatus] = None
    op_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_poll_at: Optional[float] = None


class MonitorScheduler:
    """独立协程调度器：超时熔断、指数退避、auth_expired 立即挂起与串行凭据恢复。"""

    def __init__(
        self,
        plugins: list[BaseMonitorPlugin],
        storage: AsyncStorage,
        ws_hub: WebSocketHub,
        alert_router: Optional[AlertRouter] = None,
        secret_store: Any = None,
        base_backoff_sec: float = 2.0,
        max_backoff_sec: float = 60.0,
        load_failures: list[PluginLoadFailure] | None = None,
        features_for: Callable[[BaseMonitorPlugin], list[str]] | None = None,
        builtin_plugin_types: set[str] | None = None,
    ) -> None:
        self.storage = storage
        self.ws_hub = ws_hub
        self.alert_router = alert_router or AlertRouter(storage=storage)
        self.secret_store = secret_store
        self.base_backoff_sec = base_backoff_sec
        self.max_backoff_sec = max_backoff_sec
        self._features_for = features_for
        self._builtin_plugin_types = builtin_plugin_types
        self._fingerprint_salts: dict[str, bytes] = {}

        self._states: dict[str, ModuleRuntimeState] = {
            p.module_id: ModuleRuntimeState(plugin=p) for p in plugins
        }
        self._legacy_site_histories: dict[tuple[str, str], tuple[str, str]] = {}
        for plugin in plugins:
            if plugin.plugin_type != "https_probe":
                continue
            parent = plugin.config.get("parent_server_id")
            site_id = getattr(plugin, "legacy_site_id", None)
            if isinstance(parent, str) and parent.strip() and site_id:
                for before, after in (("result", "result"), ("http_status", "http_status"), ("latency_ms", "response_ms")):
                    self._legacy_site_histories[parent.strip(), f"site_{site_id}_{before}"] = (plugin.module_id, after)
        self._load_failures = {
            failure.module_id: failure for failure in load_failures or []
            if failure.module_id and failure.module_id not in self._states
        }
        self._unavailable = {
            module_id: self._load_failure_snapshot(module_id, failure)
            for module_id, failure in self._load_failures.items()
        }
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._wake_events: dict[str, asyncio.Event] = {
            p.module_id: asyncio.Event() for p in plugins
        }
        self._running = False
        self._global_muted_until: Optional[int] = None

    @property
    def configured_ids(self) -> list[str]:
        return [*self._states, *self._unavailable]

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        external_ids = {module_id for module_id, state in self._states.items() if state.plugin.external_plugin}
        if self._builtin_plugin_types is not None:
            # A removed or disabled plugin can still have a visible incident or alert history.
            historical_types = await self.storage.historical_plugin_types()
            external_ids.update(module_id for module_id, kind in historical_types.items()
                                if kind not in self._builtin_plugin_types and module_id not in self._states)
        for module_id in external_ids:
            self._fingerprint_salts[module_id] = await self.storage.prepare_external_fingerprints(module_id)
        await self.storage.checkpoint_migrated_fingerprints()
        saved_mute = await self.storage.get_kv("global_muted_until")
        if saved_mute:
            try:
                val = int(saved_mute)
                if val > int(time.time()):
                    self._global_muted_until = val
            except ValueError:
                pass

        for module_id, snapshot in self._unavailable.items():
            history = await self._load_failure_history(snapshot, self._load_failures[module_id].plugin_type)
            dismissed_key = await self.storage.get_kv(f"alert-dismissed:{module_id}")
            current = self._with_alert_key(history or snapshot, dismissed_key)
            self._unavailable[module_id] = current
            observations, _ = observe_incidents(current, [current])
            await self.storage.sync_incidents(module_id, current.category, observations, current.updated_at,
                                              resolve_missing=False, count_observation=False)

        for module_id, state in self._states.items():
            await self.storage.sync_incidents(
                module_id, ModuleCategory.CUSTOM, [], int(time.time()), resolve_missing=False,
                recovered_fingerprints={"module_load_failed"},
            )
            state.dismissed_alert_key = await self.storage.get_kv(f"alert-dismissed:{module_id}") or None
            try:
                saved_collection = await self.storage.get_kv(f"collection:{module_id}")
                if saved_collection:
                    state.collection = CollectionDiagnostics.model_validate_json(saved_collection)
            except Exception:
                logger.warning("Could not read collection diagnostics")
            saved_mod_mute = await self.storage.get_kv(f"mute:{module_id}")
            if saved_mod_mute:
                try:
                    val = int(saved_mod_mute)
                    if val > int(time.time()):
                        state.muted_until = val
                except ValueError:
                    pass

            restored = await self._restore_snapshot(state)
            saved_susp = await self.storage.get_kv(f"suspended:{module_id}")
            if saved_susp:
                try:
                    susp_data = json.loads(saved_susp)
                except ValueError:
                    susp_data = None
                if isinstance(susp_data, dict) and susp_data.get("suspended") is True and (
                    not restored or state.snapshot.status != ModuleStatus.AUTH_EXPIRED
                ):
                    state.suspended = True
                    snapshot = self._build_persisted_auth_expired_snapshot(state, susp_data)
                    previous = state.collection or CollectionDiagnostics(result=CollectionResult.AUTH_EXPIRED)
                    state.collection = previous.model_copy(update={
                        "result": CollectionResult.AUTH_EXPIRED,
                        "reason": self._collection_reason(state, snapshot, CollectionResult.AUTH_EXPIRED),
                    })
                    self._set_snapshot(state, snapshot)
                    state.restored = True
                    state.next_poll_at = None
                    state.incident_fingerprints = {AlertRouter.snapshot_fingerprint(snapshot)}

        for module_id, state in self._states.items():
            if not state.suspended:
                self._spawn_module_task(module_id)

    @staticmethod
    def _load_failure_snapshot(module_id: str, failure: PluginLoadFailure) -> ModuleSnapshot:
        try:
            category = ModuleCategory(failure.category)
        except ValueError:
            category = ModuleCategory.CUSTOM
        return ModuleSnapshot(
            module_id=module_id,
            category=category,
            name=failure.name or module_id,
            status=ModuleStatus.ERROR,
            updated_at=int(time.time()),
            poll_interval_sec=failure.poll_interval_sec or 60,
            summary=ModuleSummary(
                badge_label="状态", badge_value="加载失败",
                sub_text="修正后重开大屏", alert_level=AlertLevel.ERROR,
                alert_msg=failure.reason, alert_fingerprint="module_load_failed",
            ),
            detail=ModuleDetail(collection=CollectionDiagnostics(
                result=CollectionResult.COLLECTION_FAILED, reason=failure.reason, paused=True,
            )),
        )

    async def _load_failure_history(self, snapshot: ModuleSnapshot, plugin_type: str | None) -> ModuleSnapshot | None:
        raw = await self.storage.get_kv(f"snapshot:{snapshot.module_id}")
        if not raw:
            return None
        try:
            stored = StoredModuleSnapshot.model_validate_json(raw)
        except ValueError:
            return None
        previous = stored.snapshot
        if stored.plugin_type != plugin_type or previous.module_id != snapshot.module_id or previous.category != snapshot.category:
            return None
        detail = snapshot.detail.model_copy(update={
            "metrics": [item.model_copy(update={"value": "—", "numeric_value": None, "status": ModuleStatus.STALE})
                        for item in previous.detail.metrics],
            "chart_series_keys": previous.detail.chart_series_keys,
        })
        return snapshot.model_copy(update={"detail": detail})

    async def _restore_snapshot(self, state: ModuleRuntimeState) -> bool:
        plugin = state.plugin
        try:
            value = await self.storage.get_kv(f"snapshot:{plugin.module_id}")
            if not value:
                return False
            stored = StoredModuleSnapshot.model_validate_json(value)
        except Exception:
            logger.warning("Could not read stored module snapshot")
            return False

        snapshot = stored.snapshot
        now = time.time()
        if (stored.plugin_type != plugin.plugin_type or snapshot.module_id != plugin.module_id
                or snapshot.category != (plugin.config.get("category") or snapshot.category)
                or not 0 < snapshot.updated_at <= now + 60):
            return False

        if plugin.plugin_type == "website":
            snapshot.summary.alert_msg = redact_legacy_website_alert(snapshot.summary.alert_msg)
            stored.collection.reason = redact_legacy_website_alert(stored.collection.reason)
            # Old website diagnostics included raw exceptions, TLS targets and keyword values.
            raw = snapshot.detail.raw_error or ""
            if ": " in raw or "Keyword " in raw or "SSL handshake timeout after " in raw:
                snapshot.detail.raw_error = None

        if plugin.plugin_type == "server_node":
            # Older caches can contain signed URLs and unredacted network errors.
            snapshot.detail.raw_error = None
            for metric in snapshot.detail.metrics:
                if metric.key.startswith("site_") and metric.key.endswith("_url"):
                    metric.value = display_site_url(metric.value)

        if hasattr(plugin, "site_checks"):
            # Site checks moved to independent modules must not reappear in a restored server snapshot.
            configured = {f"site_{key}_" for key in plugin.site_checks}
            old = {m.key[:-3] for m in snapshot.detail.metrics if m.key.startswith("site_") and m.key.endswith("_url")}
            removed = old - configured
            if removed:
                fingerprints = {f"{prefix}failed" for prefix in removed}
                if snapshot.summary.alert_fingerprint in fingerprints or stored.incident_fingerprints & fingerprints:
                    return False  # Wait for fresh SSH results before publishing health.
                removed_keys = {f"{prefix}{suffix}" for prefix in removed
                                for suffix in ("url", "result", "http_status", "latency_ms")}
                snapshot.detail.metrics = [m for m in snapshot.detail.metrics if m.key not in removed_keys]
                snapshot.detail.chart_series_keys = [key for key in snapshot.detail.chart_series_keys
                                                     if key not in removed_keys]
                stored.incident_fingerprints -= fingerprints

        try:
            snapshot = self._with_plugin_declarations(plugin, snapshot)
        except ValueError:
            return False
        interval = max(1, plugin.poll_interval_sec)
        visible = snapshot.model_copy(update={
            "name": plugin.name,
            "poll_interval_sec": interval,
            "muted_until": state.muted_until,
            "summary": snapshot.summary.model_copy(update={
                "alert_dismissed": bool(snapshot.summary.alert_key and snapshot.summary.alert_key == state.dismissed_alert_key),
            }),
        })
        state.suspended = stored.suspended or snapshot.status == ModuleStatus.AUTH_EXPIRED
        state.incident_fingerprints = stored.incident_fingerprints
        try:
            plugin.restore_snapshot(visible)
        except Exception:
            logger.warning("Could not restore plugin cache")
            if not state.suspended:
                return False

        state.restored = True
        state.fail_count = stored.fail_count
        deadline = stored.next_poll_at
        if deadline is not None and not stored.fail_count:
            deadline += interval - snapshot.poll_interval_sec
        if state.suspended:
            deadline = None
        elif deadline is not None:
            max_delay = max(interval, self.max_backoff_sec, getattr(plugin, "min_retry_interval_sec", 0))
            deadline = min(deadline, now + max_delay + getattr(plugin, "jitter_max_sec", 0))
            state.next_poll_at = time.monotonic() + max(0, deadline - now)
        state.collection = stored.collection.model_copy(update={
            "next_poll_at": deadline, "collection_id": None, "consecutive_failures": state.fail_count,
        })
        state.snapshot = visible
        return True

    async def stop(self) -> None:
        self._running = False
        for ev in self._wake_events.values():
            ev.set()
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def _spawn_module_task(self, module_id: str) -> None:
        existing = self._tasks.get(module_id)
        if existing and not existing.done():
            return
        self._wake_events[module_id].clear()
        self._tasks[module_id] = asyncio.create_task(
            self._module_loop(module_id),
            name=f"scheduler-{module_id}",
        )

    async def _module_loop(self, module_id: str) -> None:
        state = self._states[module_id]
        wake_event = self._wake_events[module_id]

        while self._running and not state.suspended:
            async with state.op_lock:
                if not self._running or state.suspended:
                    break
                now_m = time.monotonic()
                if state.next_poll_at is None or now_m >= state.next_poll_at:
                    await self._execute_single_poll_locked(module_id)
                if not self._running or state.suspended:
                    break
                wait_sec = max(0.0, (state.next_poll_at or time.monotonic()) - time.monotonic())

            if wait_sec > 0:
                wake_event.clear()
                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=wait_sec)
                except asyncio.TimeoutError:
                    pass

    def _next_poll_delay(self, plugin: BaseMonitorPlugin) -> float:
        base = float(plugin.poll_interval_sec)
        jitter_max = float(getattr(plugin, "jitter_max_sec", 0.0) or 0.0)
        jitter = random.uniform(0.0, jitter_max) if jitter_max > 0 else 0.0
        return base + jitter

    def _sanitize_error(self, module_id: str, plugin: BaseMonitorPlugin, text: str) -> str:
        secrets: list[str] = []
        if self.secret_store is not None:
            try:
                secrets.extend(self.secret_store.list_secret_values(module_id))
            except Exception:
                pass
        try:
            sanitizer = getattr(plugin, "sanitize", None)
            cleaned = sanitizer(text) if callable(sanitizer) else text
        except Exception:
            cleaned = text
        return sanitize_agency_text(str(cleaned), secrets)

    async def _execute_single_poll_locked(self, module_id: str) -> float:
        state = self._states[module_id]
        plugin = state.plugin
        state.poll_count += 1
        now = int(time.time())
        started = time.monotonic()
        state.poll_started_at = now
        state.poll_id = str(time.monotonic_ns())
        try:
            await self.ws_hub.broadcast_collection_started(module_id, state.poll_id, now)
            try:
                raw_data = await asyncio.wait_for(plugin.poll(), timeout=plugin.timeout_sec)
                if state.muted_until and state.muted_until > now:
                    raw_data["muted_until"] = state.muted_until
                else:
                    state.muted_until = None
                    raw_data.setdefault("muted_until", None)

                snapshot = ModuleSnapshot.model_validate(raw_data)
                if snapshot.module_id != module_id or snapshot.category != (plugin.config.get("category") or snapshot.category):
                    raise ValueError("采集快照的模块 ID 或分类与配置不符")
                snapshot = self._with_plugin_declarations(plugin, snapshot)
                if plugin.external_plugin:
                    if module_id not in self._fingerprint_salts:
                        self._fingerprint_salts[module_id] = await self.storage.prepare_external_fingerprints(module_id)
                    snapshot = self._redact_external_snapshot(plugin, snapshot)
                snapshot, alerts_to_evaluate = self._apply_business_warnings(plugin, snapshot)
                fresh_metrics = True
            except Exception as exc:
                fresh_metrics = False
                if isinstance(exc, asyncio.TimeoutError):
                    err_msg = f"采集超时（>{plugin.timeout_sec}s）"
                    fingerprint = "poll_timeout"
                else:
                    err_msg = f"采集异常 ({type(exc).__name__})"
                    fingerprint = "poll_exception"
                snapshot = self._build_error_snapshot(state, err_msg, now, fingerprint=fingerprint)
                alerts_to_evaluate = [snapshot]

            elapsed_ms = round((time.monotonic() - started) * 1000)
            snapshot = self._set_snapshot(state, snapshot, alerts_to_evaluate)
            result = self._collection_result(snapshot)
            state.fail_count = state.fail_count + 1 if result == CollectionResult.COLLECTION_FAILED else 0
            state.suspended = result == CollectionResult.AUTH_EXPIRED
            delay = self._next_poll_delay(plugin) if fresh_metrics else self._compute_backoff(plugin, state.fail_count)
            self._record_collection(state, snapshot, now, elapsed_ms, result)
            state.restored = False
            state.poll_started_at = None
            state.next_poll_at = None if state.suspended else time.monotonic() + delay
            state.collection.next_poll_at = None if state.suspended else round(time.time() + delay, 3)
            await self._publish_snapshot(state, snapshot, alerts_to_evaluate, fresh_metrics)
            return delay
        finally:
            state.poll_started_at = None
            state.poll_id = None

    @staticmethod
    def _collection_result(snapshot: ModuleSnapshot) -> CollectionResult:
        if snapshot.status == ModuleStatus.OK:
            return CollectionResult.SUCCESS
        if snapshot.status == ModuleStatus.AUTH_EXPIRED:
            return CollectionResult.AUTH_EXPIRED
        if snapshot.status == ModuleStatus.STALE:
            return CollectionResult.STALE
        fingerprint = snapshot.summary.alert_fingerprint or ""
        if snapshot.category == ModuleCategory.SERVER and not fingerprint.startswith("poll_"):
            checks = [metric for metric in snapshot.detail.metrics if metric.key.startswith("site_") and metric.key.endswith("_result")]
            if snapshot.status == ModuleStatus.ERROR or any(metric.status in (ModuleStatus.WARN, ModuleStatus.ERROR) for metric in checks):
                usable = any(metric.status == ModuleStatus.OK for metric in checks) or any(
                    metric.key in {"ssh_status", "cpu", "memory", "disk", "tcp_ms", "proxy_latency"}
                    and metric.status in VALID_STATUSES
                    for metric in snapshot.detail.metrics
                )
                return CollectionResult.PARTIAL_FAILURE if usable else CollectionResult.COLLECTION_FAILED
        if snapshot.status == ModuleStatus.ERROR:
            return CollectionResult.COLLECTION_FAILED
        if snapshot.category == ModuleCategory.AGENCY:
            if fingerprint == "agency_metrics_partial":
                return CollectionResult.PARTIAL_FAILURE
            return CollectionResult.BUSINESS_WARNING
        if snapshot.category == ModuleCategory.WEBSITE and fingerprint == "ssl_check_failed":
            return CollectionResult.PARTIAL_FAILURE
        if snapshot.category == ModuleCategory.CUSTOM and fingerprint == "finance_metrics_partial":
            return CollectionResult.PARTIAL_FAILURE
        return CollectionResult.CHECK_WARNING

    def _collection_reason(self, state: ModuleRuntimeState, snapshot: ModuleSnapshot, result: CollectionResult) -> Optional[str]:
        if result == CollectionResult.SUCCESS:
            return None
        fallback = {
            CollectionResult.BUSINESS_WARNING: "采集成功，有业务指标触发预警",
            CollectionResult.CHECK_WARNING: "采集成功，有监控指标触发预警",
            CollectionResult.PARTIAL_FAILURE: "部分检查失败，仍有检查结果可用",
            CollectionResult.COLLECTION_FAILED: "本轮采集失败",
            CollectionResult.AUTH_EXPIRED: "登录态已失效，采集已暂停，请更新凭证",
            CollectionResult.STALE: "采集数据超过更新时限",
        }[result]
        summary = snapshot.summary.alert_msg
        return self._sanitize_error(snapshot.module_id, state.plugin, summary)[:500] if summary else fallback

    def _record_collection(self, state: ModuleRuntimeState, snapshot: ModuleSnapshot, attempted_at: int,
                           duration_ms: int, result: CollectionResult) -> None:
        prior_success = state.collection.last_success_at if state.collection else None
        complete = result in (CollectionResult.SUCCESS, CollectionResult.BUSINESS_WARNING, CollectionResult.CHECK_WARNING)
        state.collection = CollectionDiagnostics(
            result=result,
            consecutive_failures=state.fail_count,
            collection_id=state.poll_id,
            last_attempt_at=attempted_at,
            last_success_at=int(time.time()) if complete else prior_success,
            duration_ms=duration_ms,
            reason=self._collection_reason(state, snapshot, result),
        )

    def _compute_backoff(self, plugin: BaseMonitorPlugin, fail_count: int) -> float:
        exponent = min(60, max(0, fail_count - 1))
        exp_delay = float(min(self.base_backoff_sec * (2**exponent), self.max_backoff_sec))
        min_retry = float(getattr(plugin, "min_retry_interval_sec", 0.0) or 0.0)
        jitter_max = float(getattr(plugin, "jitter_max_sec", 0.0) or 0.0)
        jitter = random.uniform(0.0, jitter_max) if jitter_max > 0 else 0.0
        return max(min_retry, exp_delay) + jitter

    def _build_error_snapshot(
        self,
        state: ModuleRuntimeState,
        err_msg: str,
        now: int,
        fingerprint: str = "poll_error",
    ) -> ModuleSnapshot:
        plugin = state.plugin
        prev = state.snapshot
        category = (
            prev.category
            if prev
            else ModuleCategory(str(plugin.config.get("category", "custom")))
        )
        actions = (
            prev.actions
            if prev
            else [ModuleAction(id="force_poll", label="立即刷新")]
        )
        return ModuleSnapshot(
            module_id=plugin.module_id,
            category=category,
            name=plugin.name,
            status=ModuleStatus.ERROR,
            updated_at=now,
            poll_interval_sec=max(1, int(plugin.poll_interval_sec)),
            muted_until=state.muted_until,
            parent_server_id=prev.parent_server_id if prev else None,
            summary=ModuleSummary(
                badge_label="状态",
                badge_value="异常",
                sub_text=f"连续失败 {state.fail_count + 1} 次",
                alert_level=AlertLevel.ERROR,
                alert_msg=err_msg,
                alert_fingerprint=fingerprint,
            ),
            detail=ModuleDetail(
                metrics=prev.detail.metrics if prev else [],
                chart_series_keys=prev.detail.chart_series_keys if prev else [],
                raw_error=err_msg,
                site_check=prev.detail.site_check if prev else None,
                business_metrics=prev.detail.business_metrics if prev else None,
                trend_series=prev.detail.trend_series if prev else None,
            ),
            actions=actions,
        )

    def _build_persisted_auth_expired_snapshot(
        self, state: ModuleRuntimeState, susp_data: dict[str, Any]
    ) -> ModuleSnapshot:
        plugin = state.plugin
        credential_label = getattr(plugin, "credential_label", "Cookie")
        actions_fn = getattr(plugin, "_base_actions", None)
        actions = (
            actions_fn()
            if callable(actions_fn)
            else [
                ModuleAction(
                    id="update_cookie",
                    label="更新 Cookie",
                    input_type=ActionInputType.TEXT_SECRET,
                    placeholder="粘贴最新 Cookie（仅加密保存在本地）",
                ),
                ModuleAction(id="force_poll", label="立即刷新", input_type=ActionInputType.NONE),
                ModuleAction(id="mute_1h", label="静音 1 小时", input_type=ActionInputType.NONE),
            ]
        )
        cat_raw = str(susp_data.get("category") or plugin.config.get("category", "agency"))
        alert_msg = str(susp_data.get("alert_msg") or "登录态已失效，采集已暂停，请更新凭证")
        updated_at = int(susp_data.get("updated_at") or int(time.time()))
        return ModuleSnapshot(
            module_id=plugin.module_id,
            category=ModuleCategory(cat_raw),
            name=plugin.name,
            status=ModuleStatus.AUTH_EXPIRED,
            updated_at=updated_at,
            poll_interval_sec=max(1, int(plugin.poll_interval_sec)),
            muted_until=state.muted_until,
            summary=ModuleSummary(
                badge_label="状态",
                badge_value="凭证失效",
                sub_text=f"已恢复挂起状态，等待更新 {credential_label}",
                alert_level=AlertLevel.ERROR,
                alert_msg=alert_msg,
                alert_fingerprint=susp_data.get("alert_fingerprint", "auth_expired"),
            ),
            detail=ModuleDetail(
                metrics=[],
                chart_series_keys=list(getattr(plugin, "chart_series_keys", ("balance", "orders_today"))),
                raw_error=alert_msg,
            ),
            actions=actions,
        )

    @staticmethod
    def _with_plugin_declarations(plugin: BaseMonitorPlugin, snapshot: ModuleSnapshot) -> ModuleSnapshot:
        detail = snapshot.detail
        fields = {
            key: getattr(plugin, key)
            for key in ("business_metrics", "trend_series")
            if getattr(plugin, key) is not None
        }
        if fields:
            detail = ModuleDetail.model_validate({**detail.model_dump(), **fields})
        parent = plugin.config.get("parent_server_id") if snapshot.category == ModuleCategory.WEBSITE else None
        return snapshot.model_copy(update={
            "name": plugin.name, "detail": detail,
            "parent_server_id": parent.strip() or None if isinstance(parent, str) else None,
        })

    def _redact_external_snapshot(self, plugin: BaseMonitorPlugin, snapshot: ModuleSnapshot) -> ModuleSnapshot:
        store = self.secret_store or plugin.secret_store
        secrets = store.list_secret_values(plugin.module_id) if store else []
        data = snapshot.model_dump()

        def clean(fields, keys):
            for key in keys:
                value = fields.get(key)
                if isinstance(value, str):
                    fields[key] = sanitize_agency_text(value, secrets)

        clean(data, ("name",))
        clean(data["summary"], ("badge_label", "badge_value", "sub_text", "alert_msg"))
        fingerprint = snapshot.summary.alert_fingerprint
        data["summary"]["alert_fingerprint"] = (
            external_fingerprint(self._fingerprint_salts[plugin.module_id], fingerprint)
            if fingerprint and fingerprint.strip() else None
        )
        clean(data["detail"], ("raw_error",))
        if data["detail"]["site_check"]:
            clean(data["detail"]["site_check"], ("url",))
        for metric in data["detail"]["metrics"]:
            clean(metric, ("label", "value", "unit"))
        for action in data["actions"]:
            clean(action, ("label", "placeholder"))
        return ModuleSnapshot.model_validate(data)

    @staticmethod
    def _apply_business_warnings(
        plugin: BaseMonitorPlugin, snapshot: ModuleSnapshot
    ) -> tuple[ModuleSnapshot, list[ModuleSnapshot]]:
        if snapshot.category != ModuleCategory.AGENCY or snapshot.status not in VALID_STATUSES:
            return snapshot, [snapshot]
        metrics = read_agency_business_metrics(
            snapshot.detail.metrics, plugin.plugin_type, declarations=snapshot.detail.business_metrics,
        )
        if metrics.unavailable_metric_keys and snapshot.status == ModuleStatus.OK:
            summary = snapshot.summary.model_copy(update={
                "alert_level": AlertLevel.WARN,
                "alert_fingerprint": "agency_metrics_partial",
                "alert_msg": "部分经营指标缺数",
            })
            snapshot = snapshot.model_copy(update={"status": ModuleStatus.WARN, "summary": summary})
        warnings = business_warnings(metrics, plugin.config.get("params") or {})
        if not warnings:
            return snapshot, [snapshot]

        alerts = [snapshot] if snapshot.status == ModuleStatus.WARN else []
        for fingerprint, message in warnings:
            summary = snapshot.summary.model_copy(update={
                "alert_level": AlertLevel.WARN,
                "alert_fingerprint": fingerprint,
                "alert_msg": message,
            })
            alerts.append(snapshot.model_copy(update={"status": ModuleStatus.WARN, "summary": summary}))

        summary = alerts[0].summary.model_copy(update={
            "alert_level": AlertLevel.WARN,
            "alert_msg": "；".join(item.summary.alert_msg for item in alerts if item.summary.alert_msg),
        })
        return snapshot.model_copy(update={"status": ModuleStatus.WARN, "summary": summary}), alerts

    @staticmethod
    def _with_alert_key(
        snapshot: ModuleSnapshot,
        dismissed_key: str | None,
        alerts: list[ModuleSnapshot] | None = None,
        *,
        include_server_sites: bool = False,
    ) -> ModuleSnapshot:
        key = None
        if snapshot.status != ModuleStatus.OK:
            fingerprints = {AlertRouter.snapshot_fingerprint(item) for item in alerts or [snapshot]}
            if include_server_sites and snapshot.category == ModuleCategory.SERVER:
                observations, _ = observe_incidents(snapshot, alerts or [snapshot], include_server_sites=True)
                fingerprints.update(incident.fingerprint for incident in observations)
            key = alert_key(snapshot.status.value, fingerprints)
        return snapshot.model_copy(update={
            "summary": snapshot.summary.model_copy(update={
                "alert_key": key,
                "alert_dismissed": key is not None and key == dismissed_key,
            }),
        })

    def _set_snapshot(
        self, state: ModuleRuntimeState, snapshot: ModuleSnapshot, alerts: list[ModuleSnapshot] | None = None,
    ) -> ModuleSnapshot:
        snapshot = self._with_alert_key(
            snapshot, state.dismissed_alert_key, alerts, include_server_sites=not state.plugin.external_plugin,
        )
        state.snapshot = snapshot
        return snapshot

    async def _save_snapshot(self, state: ModuleRuntimeState) -> None:
        if state.snapshot is None or state.collection is None:
            return
        plugin = state.plugin
        try:
            store = self.secret_store or plugin.secret_store
            secrets = store.list_secret_values(plugin.module_id) if store else []
            snapshot = state.snapshot.model_dump(mode="json")

            def clean(value: str | None) -> str | None:
                return sanitize_agency_text(value, secrets) if value is not None else None

            # Persist the typed display snapshot, never the upstream response or plugin configuration.
            # Identifiers are required for history lookup and action routing.
            snapshot["name"] = clean(snapshot["name"])
            for field in ("badge_label", "badge_value", "sub_text", "alert_msg"):
                snapshot["summary"][field] = clean(snapshot["summary"][field])
            snapshot["detail"]["raw_error"] = clean(snapshot["detail"]["raw_error"])
            snapshot["detail"]["collection"] = None
            for metric in snapshot["detail"]["metrics"]:
                for field in ("label", "value", "unit"):
                    metric[field] = clean(metric[field])
            for action in snapshot["actions"]:
                for field in ("label", "placeholder"):
                    action[field] = clean(action[field])
            collection = state.collection.model_copy(update={"reason": clean(state.collection.reason)})
            stored = StoredModuleSnapshot(
                plugin_type=plugin.plugin_type, snapshot=ModuleSnapshot.model_validate(snapshot),
                collection=collection, next_poll_at=None if state.suspended else collection.next_poll_at,
                fail_count=state.fail_count, suspended=state.suspended, incident_fingerprints=state.incident_fingerprints,
            )
            await self.storage.set_kv(f"snapshot:{plugin.module_id}", stored.model_dump_json())
        except Exception:
            logger.warning("Could not persist module snapshot")
            state.collection.persistence_error = "本轮快照未能保存，请检查本地数据库。"

    async def _publish_snapshot(
        self, state: ModuleRuntimeState, snapshot: ModuleSnapshot, alerts_to_evaluate: list[ModuleSnapshot],
        fresh_metrics: bool,
    ) -> None:
        module_id = snapshot.module_id
        incidents: list[Incident] = []
        alerts: list[AlertEvent] = []
        desktop_events: list[DesktopNotificationEvent] = []
        try:
            suspended = json.dumps({
                "suspended": True, "alert_msg": snapshot.summary.alert_msg,
                "alert_fingerprint": snapshot.summary.alert_fingerprint, "updated_at": snapshot.updated_at,
                "category": snapshot.category.value, "name": snapshot.name,
            }, ensure_ascii=False) if state.suspended else ""
            await self.storage.set_kv(f"suspended:{module_id}", suspended)
            if not state.suspended and fresh_metrics:
                await self.storage.record_metrics(module_id, snapshot.detail.metrics, snapshot.updated_at)
            await self.storage.set_kv(
                f"collection:{module_id}", state.collection.model_dump_json(include={
                    "result", "consecutive_failures", "last_attempt_at", "last_success_at", "duration_ms",
                }),
            )
            if state.dismissed_alert_key and not snapshot.summary.alert_dismissed:
                await self.storage.set_kv(f"alert-dismissed:{module_id}", "")
                state.dismissed_alert_key = None
            incidents = await self._sync_snapshot_incidents(state, snapshot, alerts_to_evaluate)
            for alert_snapshot in alerts_to_evaluate:
                alert, desktop = await self.alert_router.evaluate(
                    snapshot=alert_snapshot, module_muted_until=state.muted_until,
                    global_muted_until=self._global_muted_until,
                )
                if alert is not None:
                    alerts.append(alert)
                if desktop is not None and not snapshot.summary.alert_dismissed:
                    desktop_events.append(desktop)
            await self._save_snapshot(state)
        except Exception:
            # A previous write may already be committed. The next scheduled attempt takes a new sample.
            state.collection.persistence_error = "本轮结果未能完整保存，请检查本地数据库。"
            logger.warning("Could not persist collection results for module %s", module_id)
        await self.ws_hub.broadcast_snapshot(
            self._snapshot_for_display(state, snapshot), self.compute_global_stats(), alerts[0] if alerts else None,
            additional_alerts=alerts[1:], incidents=incidents,
            collection_id=state.collection.collection_id if state.collection else None,
        )
        for desktop in desktop_events:
            await self.ws_hub.broadcast_desktop_notify(desktop)

    async def _sync_snapshot_incidents(
        self, state: ModuleRuntimeState, snapshot: ModuleSnapshot, alerts: list[ModuleSnapshot], *,
        count_observation: bool = True,
    ) -> list[Incident]:
        observations, recovered = observe_incidents(
            snapshot, alerts, plugin_type=state.plugin.plugin_type, include_server_sites=not state.plugin.external_plugin,
        )
        state.incident_fingerprints = {item.fingerprint for item in observations}
        sanitized = [item.model_copy(update={
            "message": self._sanitize_error(snapshot.module_id, state.plugin, item.message),
        }) for item in observations]
        return await self.storage.sync_incidents(
            snapshot.module_id,
            snapshot.category,
            sanitized,
            snapshot.updated_at,
            resolve_missing=snapshot.status in VALID_STATUSES,
            keep_open=unverified_warnings(snapshot),
            recovered_fingerprints=recovered,
            dismissed_at=int(time.time()) if snapshot.summary.alert_dismissed else None,
            count_observation=count_observation,
        )

    @staticmethod
    def _stale_deadline(state: ModuleRuntimeState, snapshot: ModuleSnapshot) -> Optional[int]:
        if not state.suspended and snapshot.status in VALID_STATUSES:
            return snapshot.updated_at + 2 * snapshot.poll_interval_sec + 1
        return None

    def _apply_stale_status(self, state: ModuleRuntimeState, snapshot: ModuleSnapshot) -> ModuleSnapshot:
        deadline = self._stale_deadline(state, snapshot)
        if deadline is not None and int(time.time()) >= deadline:
            stale_snapshot = snapshot.model_copy(
                update={
                    "status": ModuleStatus.STALE,
                    "summary": snapshot.summary.model_copy(
                        update={
                            "alert_level": AlertLevel.WARN,
                            "alert_msg": f"数据已超过 {2 * snapshot.poll_interval_sec}s 未更新",
                            "alert_fingerprint": "stale",
                        }
                    ),
                }
            )
            return self._with_alert_key(stale_snapshot, state.dismissed_alert_key)
        return snapshot

    def _snapshot_for_display(self, state: ModuleRuntimeState, snapshot: ModuleSnapshot) -> ModuleSnapshot:
        deadline = self._stale_deadline(state, snapshot)
        visible = self._apply_stale_status(state, snapshot)
        collection = state.collection or CollectionDiagnostics(result=self._collection_result(snapshot))
        next_poll_at = None
        if self._running and not state.suspended and state.poll_started_at is None:
            next_poll_at = collection.next_poll_at
        details = collection.model_copy(update={
            "result": CollectionResult.STALE if visible.status == ModuleStatus.STALE else collection.result,
            "reason": visible.summary.alert_msg if visible is not snapshot else collection.reason,
            "last_attempt_at": state.poll_started_at if state.poll_started_at is not None else collection.last_attempt_at,
            "duration_ms": None if state.poll_started_at is not None else collection.duration_ms,
            "next_poll_at": next_poll_at,
            "paused": state.suspended,
            "in_progress": state.poll_started_at is not None,
            "restored": state.restored,
            "stale_after_at": deadline,
        })
        features = self._features_for(state.plugin) if self._features_for else []
        return visible.model_copy(update={"detail": visible.detail.model_copy(update={
            "collection": details, "features": features,
        })})

    def get_snapshots(self, *, include_collection: bool = True) -> list[ModuleSnapshot]:
        result: list[ModuleSnapshot] = []
        for state in self._states.values():
            if state.plugin.config.get("enabled", True) and state.snapshot is not None:
                display = self._snapshot_for_display if include_collection else self._apply_stale_status
                result.append(display(state, state.snapshot))
        result.extend(self._unavailable.values())
        return result

    def get_state(self, module_id: str) -> Optional[ModuleRuntimeState]:
        return self._states.get(module_id)

    def history_target(self, module_id: str, metric_key: str) -> tuple[str, str]:
        return self._legacy_site_histories.get((module_id, metric_key), (module_id, metric_key))

    def get_active_collections(self) -> dict[str, str]:
        return {
            module_id: state.poll_id for module_id, state in self._states.items()
            if state.poll_id is not None and state.poll_started_at is not None
        }

    def compute_global_stats(self) -> GlobalStats:
        snapshots = self.get_snapshots(include_collection=False)
        agency_metrics: dict[str, AgencyBusinessMetrics | None] = {}
        now = int(time.time())
        global_muted = self._global_muted_until if (self._global_muted_until and self._global_muted_until > now) else None

        stats = GlobalStats(global_muted_until=global_muted)
        for snap in snapshots:
            stats.total_modules += 1
            is_ok = snap.status == ModuleStatus.OK
            if is_ok:
                stats.healthy_modules += 1
            else:
                stats.alert_count += 1
            if snap.status == ModuleStatus.AUTH_EXPIRED:
                stats.auth_expired_count += 1

            if snap.category == ModuleCategory.SERVER:
                stats.server_total += 1
                if is_ok:
                    stats.server_ok += 1
                if snap.status in VALID_STATUSES:
                    stats.server_online += 1
            elif snap.category == ModuleCategory.WEBSITE:
                failure = self._load_failures.get(snap.module_id)
                if failure is None or not failure.coverage_excluded:
                    stats.website_total += 1
                if is_ok and failure is None:
                    stats.website_ok += 1
            elif snap.category == ModuleCategory.AGENCY:
                agency_metrics[snap.module_id] = None
                stats.agency_total += 1
                if is_ok:
                    stats.agency_ok += 1
                if snap.status in VALID_STATUSES:
                    stats.agency_collected_ok += int(self._collection_result(snap) != CollectionResult.PARTIAL_FAILURE)
                    plugin_type = self._states[snap.module_id].plugin.plugin_type
                    metrics = read_agency_business_metrics(
                        snap.detail.metrics, plugin_type, declarations=snap.detail.business_metrics,
                    )
                    agency_metrics[snap.module_id] = metrics
                    if metrics.cny_withdrawable is not None:
                        stats.cny_withdrawable_total += metrics.cny_withdrawable
                        stats.cny_withdrawable_source_count += 1
                    stats.coin_balance_total += metrics.coin_balance or 0.0
                    stats.month_new_users_total += metrics.month_new_users or 0
                    stats.expiring_soon_total += metrics.expiring_soon
                    stats.need_visit_total += metrics.need_visit

        by_id = {snap.module_id: snap for snap in snapshots if snap.category == ModuleCategory.SERVER}
        for module_id, state in self._states.items():
            if not state.plugin.config.get("enabled", True):
                continue
            category = state.plugin.config.get("category")
            if category == ModuleCategory.AGENCY or module_id in agency_metrics:
                metrics = agency_metrics.get(module_id)
                stats.agency_breakdown.append(AgencyBreakdownItem(
                    module_id=module_id,
                    name=state.plugin.name,
                    cny_withdrawable=metrics.cny_withdrawable if metrics is not None else None,
                    month_new_users=metrics.month_new_users if metrics is not None else None,
                ))
            if state.snapshot is None:
                stats.server_total += int(category == ModuleCategory.SERVER)
                stats.website_total += int(category == ModuleCategory.WEBSITE)
            if state.plugin.plugin_type == "demo_finance":
                stats.finance_configured_total += 1
            checks = getattr(state.plugin, "site_checks", None)
            if checks is not None or module_id in by_id:
                ok, total = server_site_coverage(by_id.get(module_id), checks)
                stats.server_sites_ok += ok
                stats.server_sites_total += total
        for module_id, snapshot in self._unavailable.items():
            if snapshot.category == ModuleCategory.AGENCY:
                stats.agency_breakdown.append(AgencyBreakdownItem(module_id=module_id, name=snapshot.name))
            if self._load_failures[module_id].plugin_type == "demo_finance":
                stats.finance_configured_total += 1
        stats.agency_configured_total = len(stats.agency_breakdown)
        for field_name in ("cny_withdrawable_total", "coin_balance_total"):
            total = getattr(stats, field_name)
            setattr(stats, field_name, round(total, 2) if math.isfinite(total) else 0.0)
        stats.agency_balance_total = stats.cny_withdrawable_total
        stats.pending_todo_count = stats.expiring_soon_total + stats.need_visit_total + stats.auth_expired_count
        return stats

    async def trigger_poll(self, module_id: str, resume: bool = False) -> Optional[ModuleSnapshot]:
        state = self._states.get(module_id)
        if state is None:
            return None

        async with state.op_lock:
            if state.suspended and not resume:
                return self._snapshot_for_display(state, state.snapshot) if state.snapshot else None
            if resume:
                state.suspended = False

            await self._execute_single_poll_locked(module_id)

            if self._running and not state.suspended:
                task = self._tasks.get(module_id)
                if task is None or task.done():
                    self._spawn_module_task(module_id)
                else:
                    self._wake_events[module_id].set()

            return self._snapshot_for_display(state, state.snapshot) if state.snapshot else None

    async def trigger_poll_all(self) -> None:
        tasks = [
            self.trigger_poll(module_id, resume=False)
            for module_id, state in self._states.items()
            if not state.suspended
        ]
        if tasks:
            await asyncio.gather(*tasks)

    async def execute_action(
        self, module_id: str, action_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        state = self._states.get(module_id)
        if state is None:
            if failure := self._load_failures.get(module_id):
                if action_id == "dismiss_alert":
                    snapshot = self._unavailable[module_id]
                    key = snapshot.summary.alert_key
                    if not key or key != payload.get("key"):
                        return {"ok": False, "message": "异常提示已变更，请重新查看。"}
                    incidents = await self.storage.dismiss_incidents(
                        module_id, {"module_load_failed"}, int(time.time()), reminder_key=key,
                    )
                    visible = self._with_alert_key(snapshot, key)
                    self._unavailable[module_id] = visible
                    await self.ws_hub.broadcast_snapshot(visible, self.compute_global_stats(), incidents=incidents)
                    return {"ok": True, "message": "已关闭当前异常提示"}
                return {"ok": False, "message": failure.reason}
            return {"ok": False, "message": f"Unknown module_id: {module_id}"}

        if action_id == "dismiss_alert":
            async with state.op_lock:
                return await self._dismiss_alert(state, payload.get("key"))

        if action_id == "mute_1h":
            until = int(time.time()) + 3600
            state.muted_until = until
            await self.storage.set_kv(f"mute:{module_id}", str(until))
            if state.snapshot:
                state.snapshot = state.snapshot.model_copy(update={"muted_until": until})
                snapshot = self._snapshot_for_display(state, state.snapshot)
                await self.ws_hub.broadcast_snapshot(snapshot, self.compute_global_stats())
            return {"ok": True, "message": "已静音 1 小时", "muted_until": until}

        if action_id == "force_poll":
            async with state.op_lock:
                if state.suspended:
                    return {"ok": False, "message": "登录态已失效，采集已挂起，请先更新凭证"}
                await self._execute_single_poll_locked(module_id)
                if self._running and not state.suspended:
                    task = self._tasks.get(module_id)
                    if task is None or task.done():
                        self._spawn_module_task(module_id)
                    else:
                        self._wake_events[module_id].set()
            return {"ok": True, "message": "已执行立即刷新"}

        try:
            action_id, payload = await state.plugin.prepare_action(action_id, payload)
        except ActionPreparationError as exc:
            return {"ok": False, "message": self._sanitize_error(module_id, state.plugin, str(exc))}
        except Exception:
            if not state.plugin.external_plugin:
                raise
            return {"ok": False, "message": "插件操作准备失败"}

        async with state.op_lock:
            try:
                res = await state.plugin.handle_action(action_id, payload)
            except Exception:
                if not state.plugin.external_plugin:
                    raise
                return {"ok": False, "message": "插件操作执行失败"}
            if state.plugin.external_plugin:
                res = {
                    **{key: bool(res[key]) for key in ("ok", "verify_once", "resume_polling") if key in res},
                    "message": self._sanitize_error(module_id, state.plugin, str(res.get("message", ""))),
                }
            if not res.get("ok"):
                return res

            if res.get("verify_once"):
                await self._execute_single_poll_locked(module_id)
                snap = state.snapshot
                if snap and snap.status in (ModuleStatus.OK, ModuleStatus.WARN):
                    state.suspended = False
                    if self._running:
                        old_task = self._tasks.get(module_id)
                        if old_task and not old_task.done():
                            old_task.cancel()
                            await asyncio.gather(old_task, return_exceptions=True)
                        self._spawn_module_task(module_id)
                    return {"ok": True, "message": "凭证验证成功，已恢复定时监控"}

                state.suspended = True
                state.next_poll_at = None
                if snap and snap.status != ModuleStatus.AUTH_EXPIRED:
                    err_msg = snap.summary.alert_msg or "凭证验证失败，采集继续挂起"
                    updated_snap = snap.model_copy(
                        update={
                            "summary": snap.summary.model_copy(
                                update={"alert_msg": self._sanitize_error(module_id, state.plugin, err_msg)}
                            )
                        }
                    )
                    state.snapshot = updated_snap
                    await self.ws_hub.broadcast_snapshot(self._snapshot_for_display(state, updated_snap), self.compute_global_stats())
                await self._save_snapshot(state)
                reason = (
                    (state.snapshot.summary.alert_msg if state.snapshot else None)
                    or "凭证验证失败，采集仍处于挂起状态"
                )
                return {"ok": False, "message": self._sanitize_error(module_id, state.plugin, reason)}

            resume = bool(res.get("resume_polling", False))
            if resume or not state.suspended:
                if resume:
                    state.suspended = False
                await self._execute_single_poll_locked(module_id)
                if self._running and not state.suspended:
                    task = self._tasks.get(module_id)
                    if task is None or task.done():
                        self._spawn_module_task(module_id)
                    else:
                        self._wake_events[module_id].set()
            return res

    async def _dismiss_alert(self, state: ModuleRuntimeState, key: Any) -> dict[str, Any]:
        current = state.snapshot
        if current is None or not isinstance(key, str) or not key:
            return {"ok": False, "message": "当前没有可关闭的异常提示"}
        visible = self._apply_stale_status(state, current)
        if visible.summary.alert_key != key:
            return {"ok": False, "message": "异常提示已变更，请查看当前提示"}
        if not visible.summary.alert_dismissed:
            fingerprints = state.incident_fingerprints
            if visible.status == ModuleStatus.STALE and current.status != ModuleStatus.STALE:
                fingerprints = {AlertRouter.snapshot_fingerprint(visible)}
                await self.storage.sync_incidents(
                    current.module_id, current.category,
                    [IncidentObservation(fingerprint="stale", level=AlertLevel.WARN,
                                         message=visible.summary.alert_msg or "采集数据陈旧")],
                    current.updated_at + 2 * current.poll_interval_sec + 1,
                    resolve_missing=False, count_observation=False,
                )
            incidents = await self.storage.dismiss_incidents(
                current.module_id, fingerprints, int(time.time()), reminder_key=key,
            )
            state.dismissed_alert_key = key
            current = current.model_copy(update={
                "summary": current.summary.model_copy(update={"alert_dismissed": current.summary.alert_key == key}),
            })
            state.snapshot = current
            visible = self._snapshot_for_display(state, current)
            await self.ws_hub.broadcast_snapshot(visible, self.compute_global_stats(), incidents=incidents)
        return {"ok": True, "message": "已关闭当前异常提示"}

    async def set_global_mute(self, duration_sec: int) -> Optional[int]:
        if duration_sec <= 0:
            self._global_muted_until = None
            await self.storage.set_kv("global_muted_until", "0")
        else:
            until = int(time.time()) + duration_sec
            self._global_muted_until = until
            await self.storage.set_kv("global_muted_until", str(until))
        await self.ws_hub.broadcast_global_stats(self.compute_global_stats())
        return self._global_muted_until
