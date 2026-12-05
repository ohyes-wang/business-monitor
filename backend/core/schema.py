from __future__ import annotations

import math
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class ModuleStatus(str, Enum):
    """统一状态枚举（严格固定 5 种）。"""

    OK = "ok"
    WARN = "warn"
    ERROR = "error"
    AUTH_EXPIRED = "auth_expired"
    STALE = "stale"


_MODULE_STATUS_SEVERITY = {
    ModuleStatus.OK: 0,
    ModuleStatus.STALE: 1,
    ModuleStatus.WARN: 2,
    ModuleStatus.ERROR: 3,
    ModuleStatus.AUTH_EXPIRED: 4,
}


def module_status_severity(status: ModuleStatus) -> int:
    return _MODULE_STATUS_SEVERITY.get(status, 0)


class ModuleCategory(str, Enum):
    """模块分类枚举。"""

    SERVER = "server"
    WEBSITE = "website"
    AGENCY = "agency"
    CUSTOM = "custom"


class ActionInputType(str, Enum):
    """动态操作输入类型枚举。"""

    NONE = "none"
    TEXT = "text"
    TEXT_SECRET = "text_secret"
    CONFIRM = "confirm"
    CREDENTIALS = "credentials"


class AlertLevel(str, Enum):
    """摘要告警等级。"""

    OK = "ok"
    WARN = "warn"
    ERROR = "error"


CounterPolicy = Literal["cumulative", "monthly", "monthly-net"]
ReportRole = Literal[
    "today_sales", "today_commission", "today_points", "today_lines",
    "commission_delta", "earnings_delta", "coin_income_delta",
]
BusinessMetricRole = Literal[
    "withdrawable_cny", "month_new_users", "coin_balance", "coin_alert_balance", "expiring_soon", "need_visit",
]
AgencyTrendRole = Literal["balance", "registrations", "volume", "earnings", "expiring", "followups"]


class MetricItem(BaseModel):
    key: str
    label: str
    value: str
    numeric_value: Optional[float] = None
    unit: Optional[str] = None
    status: ModuleStatus = ModuleStatus.OK
    counter_policy: CounterPolicy | None = None
    report_role: ReportRole | None = None

    @field_validator("numeric_value", mode="before")
    @classmethod
    def ignore_boolean_value(cls, value: Any) -> Any:
        return None if isinstance(value, bool) else value

    @field_validator("numeric_value")
    @classmethod
    def ignore_nonfinite_value(cls, value: float | None) -> float | None:
        return value if value is not None and math.isfinite(value) else None


class ModuleSummary(BaseModel):
    badge_label: str
    badge_value: str
    sub_text: str = ""
    alert_level: AlertLevel = AlertLevel.OK
    alert_msg: Optional[str] = None
    alert_fingerprint: Optional[str] = None
    alert_key: Optional[str] = None
    alert_dismissed: bool = False


class CollectionResult(str, Enum):
    SUCCESS = "success"
    BUSINESS_WARNING = "business_warning"
    CHECK_WARNING = "check_warning"
    PARTIAL_FAILURE = "partial_failure"
    COLLECTION_FAILED = "collection_failed"
    AUTH_EXPIRED = "auth_expired"
    STALE = "stale"


class CollectionDiagnostics(BaseModel):
    result: CollectionResult
    consecutive_failures: int = Field(default=0, ge=0)
    persistence_error: str | None = None
    collection_id: str | None = None
    last_attempt_at: Optional[int] = None
    last_success_at: Optional[int] = None
    next_poll_at: Optional[float] = None
    duration_ms: Optional[int] = None
    reason: Optional[str] = None
    paused: bool = False
    in_progress: bool = False
    restored: bool = False
    stale_after_at: Optional[int] = None


class SiteCheckDetail(BaseModel):
    url: str
    status: ModuleStatus
    result_key: str = "result"
    http_status_key: str = "http_status"
    latency_key: str = "response_ms"


class ModuleDetail(BaseModel):
    metrics: list[MetricItem] = Field(default_factory=list)
    chart_series_keys: list[str] = Field(default_factory=list)
    raw_error: Optional[str] = None
    collection: Optional[CollectionDiagnostics] = None
    features: list[str] = Field(default_factory=list)
    business_metrics: dict[BusinessMetricRole, str | list[str]] | None = None
    trend_series: dict[AgencyTrendRole, str | list[str]] | None = None
    site_check: SiteCheckDetail | None = None

    @field_validator("business_metrics", "trend_series")
    @classmethod
    def verify_metric_keys(cls, declarations, info):
        for role, value in (declarations or {}).items():
            keys = [value] if isinstance(value, str) else value
            if not keys or any(not key.strip() or key != key.strip() for key in keys) or len(keys) != len(set(keys)):
                raise ValueError("指标声明需要有效且不重复的指标键")
            if info.field_name == "business_metrics" and len(keys) > 1 and role not in ("expiring_soon", "need_visit"):
                raise ValueError("该经营指标用途只能绑定一项指标")
        return declarations


class ModuleAction(BaseModel):
    id: str
    label: str
    input_type: ActionInputType = ActionInputType.NONE
    placeholder: Optional[str] = None


class SummaryModuleSnapshot(BaseModel):
    """用于 summary 频道及 HUD 的裁剪版快照，严格不含 detail 和 actions。"""

    module_id: str
    category: ModuleCategory
    name: str
    status: ModuleStatus
    updated_at: int
    poll_interval_sec: int
    muted_until: Optional[int] = None
    summary: ModuleSummary


class ModuleSnapshot(BaseModel):
    """统一卡片 JSON 契约（完整版）。"""

    module_id: str
    category: ModuleCategory
    name: str
    status: ModuleStatus
    updated_at: int
    poll_interval_sec: int
    muted_until: Optional[int] = None
    parent_server_id: str | None = None
    summary: ModuleSummary
    detail: ModuleDetail = Field(default_factory=ModuleDetail)
    actions: list[ModuleAction] = Field(default_factory=list)

    def to_summary(self) -> SummaryModuleSnapshot:
        """剥离 detail 与 actions，转换为 summary 频道安全对象。"""
        return SummaryModuleSnapshot(
            module_id=self.module_id,
            category=self.category,
            name=self.name,
            status=self.status,
            updated_at=self.updated_at,
            poll_interval_sec=self.poll_interval_sec,
            muted_until=self.muted_at if hasattr(self, "muted_at") else self.muted_until,
            summary=self.summary,
        )


class AgencyBreakdownItem(BaseModel):
    module_id: str
    name: str
    cny_withdrawable: float | None = None
    month_new_users: int | None = None


class GlobalStats(BaseModel):
    server_ok: int = 0
    server_online: int = 0
    server_total: int = 0
    website_ok: int = 0
    website_total: int = 0
    agency_ok: int = 0
    agency_collected_ok: int = 0
    agency_total: int = 0
    agency_configured_total: int = 0
    finance_configured_total: int = 0
    server_sites_ok: int = 0
    server_sites_total: int = 0
    agency_balance_total: float = 0.0
    cny_withdrawable_total: float = 0.0
    cny_withdrawable_source_count: int = 0
    coin_balance_total: float = 0.0
    month_new_users_total: int = 0
    agency_breakdown: list[AgencyBreakdownItem] = Field(default_factory=list)
    pending_todo_count: int = 0
    expiring_soon_total: int = 0
    need_visit_total: int = 0
    auth_expired_count: int = 0
    alert_count: int = 0
    total_modules: int = 0
    healthy_modules: int = 0
    global_muted_until: Optional[int] = None

    def to_payload(self, *, detail: bool) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude=None if detail else {"agency_breakdown"})


class ActionRequest(BaseModel):
    action_id: str
    payload: dict[str, Any] = Field(default_factory=dict)


class AlertEvent(BaseModel):
    id: Optional[int] = None
    module_id: str
    category: ModuleCategory
    level: AlertLevel
    fingerprint: str
    message: str
    created_at: int
    acked_at: Optional[int] = None


class IncidentObservation(BaseModel):
    fingerprint: str
    level: AlertLevel
    message: str
    metric_keys: list[str] = Field(default_factory=list, exclude=True)


class Incident(IncidentObservation):
    id: int
    module_id: str
    category: ModuleCategory
    first_seen_at: int
    last_seen_at: int
    occurrences: int
    resolved_at: Optional[int] = None
    dismissed_at: Optional[int] = None
    metric_scope_changed: bool = Field(default=False, exclude=True)


class MuteRequest(BaseModel):
    duration_sec: int = 3600


class DesktopNotificationEvent(BaseModel):
    title: str
    body: str
    level: AlertLevel
    module_id: str
    created_at: int
