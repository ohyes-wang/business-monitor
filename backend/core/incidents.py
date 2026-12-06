from __future__ import annotations

import re

from backend.core.alert_router import AlertRouter
from backend.core.business_metrics import LINE_EXPIRY_KEYS, VALID_STATUSES, read_agency_business_metrics
from backend.core.schema import AlertLevel, IncidentObservation, ModuleCategory, ModuleSnapshot, ModuleStatus


_SITE_RESULT = re.compile(r"site_([a-z0-9_-]+)_result")
_INCIDENT_STATUSES = {
    ModuleStatus.WARN: AlertLevel.WARN,
    ModuleStatus.ERROR: AlertLevel.ERROR,
    ModuleStatus.AUTH_EXPIRED: AlertLevel.ERROR,
    ModuleStatus.STALE: AlertLevel.WARN,
}


def unverified_warnings(snapshot: ModuleSnapshot) -> set[str]:
    if snapshot.category == ModuleCategory.AGENCY and snapshot.detail.business_metrics is not None:
        readings = read_agency_business_metrics(
            snapshot.detail.metrics, "", declarations=snapshot.detail.business_metrics,
        )
        return set(readings.unavailable_warnings)
    if snapshot.summary.alert_fingerprint != "agency_metrics_partial":
        return set()
    missing = {m.key for m in snapshot.detail.metrics if m.status not in VALID_STATUSES or m.numeric_value is None}
    sources = {
        "expiring_soon": {*LINE_EXPIRY_KEYS, "account_expiring_7d", "today_threeExpiredCount", "month_threeExpiredCount"},
        "need_visit": {"urgent_followups", "wages_visitCount"},
        "low_coin_balance": {"coin_balance", "money", "agentGoldSurplus"},
    }
    return {fingerprint for fingerprint, keys in sources.items() if missing & keys}


def _affected_metrics(snapshot: ModuleSnapshot, fingerprint: str, plugin_type: str) -> list[str]:
    metrics = snapshot.detail.metrics
    check = snapshot.detail.site_check
    if check is not None and (fingerprint == "https_probe_failed" or re.fullmatch(r"site_[a-z0-9_-]+_failed", fingerprint)):
        return [check.result_key, check.http_status_key, check.latency_key]
    if fingerprint == "agency_metrics_partial":
        missing = [m.key for m in metrics if m.status == ModuleStatus.STALE]
        if snapshot.detail.business_metrics is not None:
            readings = read_agency_business_metrics(metrics, plugin_type, declarations=snapshot.detail.business_metrics)
            missing.extend(sorted(readings.unavailable_metric_keys - set(missing)))
        return missing
    if fingerprint in {"finance_metrics_partial", "finance_metrics_unavailable"}:
        allowed = {"finance_gateway_balance", "finance_recharge_today", "finance_recharge_month"}
        return [m.key for m in metrics if m.key in allowed and m.status == ModuleStatus.STALE]
    if fingerprint == "resource_warn":
        return [m.key for m in metrics if m.key in {"cpu", "memory", "disk"} and m.status == ModuleStatus.WARN]
    if fingerprint in {"need_visit", "expiring_soon", "low_coin_balance"}:
        sources: dict[str, list[str]] = {}
        read_agency_business_metrics(
            metrics, plugin_type, declarations=snapshot.detail.business_metrics, warning_sources=sources,
        )
        return sources.get(fingerprint, [])
    candidates = {
        "balance_warn": ("balance",),
        "ticket_warn": ("pending_tickets",),
        "tcp_unreachable": ("tcp_ms",),
        "proxy_high_latency": ("proxy_latency",),
    }.get(fingerprint, ())
    return [m.key for m in metrics if m.key in candidates]


def observe_incidents(
    snapshot: ModuleSnapshot,
    alerts: list[ModuleSnapshot],
    *,
    plugin_type: str = "",
    include_server_sites: bool = False,
) -> tuple[list[IncidentObservation], set[str]]:
    """Combine business conditions with each independent, freshly checked site."""
    observed = {
        AlertRouter.snapshot_fingerprint(alert): IncidentObservation(
            fingerprint=AlertRouter.snapshot_fingerprint(alert),
            level=_INCIDENT_STATUSES[alert.status],
            message=alert.summary.alert_msg or "模块状态异常",
            metric_keys=_affected_metrics(snapshot, AlertRouter.snapshot_fingerprint(alert), plugin_type),
        )
        for alert in alerts
        if alert.status in _INCIDENT_STATUSES
    }
    recovered: set[str] = set()
    if not include_server_sites or snapshot.category != ModuleCategory.SERVER or snapshot.status in (
        ModuleStatus.STALE, ModuleStatus.AUTH_EXPIRED,
    ):
        return list(observed.values()), recovered

    # Scheduler-level failures retain the previous poll's metrics. They cannot resolve a site check.
    if AlertRouter.snapshot_fingerprint(snapshot).startswith("poll_"):
        return list(observed.values()), recovered

    for metric in snapshot.detail.metrics:
        site = _SITE_RESULT.fullmatch(metric.key)
        if not site:
            continue
        site_id = site[1]
        fingerprint = f"site_{site_id}_failed"
        if metric.status == ModuleStatus.OK:
            recovered.add(fingerprint)
        elif metric.status in (ModuleStatus.WARN, ModuleStatus.ERROR):
            label = "主站" if site_id == "main" else site_id.upper()
            observed[fingerprint] = IncidentObservation(
                fingerprint=fingerprint,
                level=_INCIDENT_STATUSES[metric.status],
                message=f"{label} 检查失败（{metric.value}）",
                metric_keys=[f"site_{site_id}_{suffix}" for suffix in ("result", "http_status", "latency_ms")],
            )
    return list(observed.values()), recovered
