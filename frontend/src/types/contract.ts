export type ModuleStatus = "ok" | "warn" | "error" | "auth_expired" | "stale";

export type ModuleCategory = "server" | "website" | "agency" | "custom";

export type ActionInputType = "none" | "text" | "text_secret" | "confirm" | "credentials";

export type AlertLevel = "ok" | "warn" | "error";

export interface MetricItem {
  counter_policy?: "cumulative" | "monthly" | "monthly-net" | null;
  report_role?: string | null;
  key: string;
  label: string;
  value: string;
  numeric_value: number | null;
  unit: string | null;
  status: ModuleStatus;
}

export interface ModuleSummary {
  badge_label: string;
  badge_value: string;
  sub_text: string;
  alert_level: AlertLevel;
  alert_msg: string | null;
  alert_fingerprint?: string | null;
  alert_key?: string | null;
  alert_dismissed?: boolean;
}

export type CollectionResult = "success" | "business_warning" | "check_warning" | "partial_failure" | "collection_failed" | "auth_expired" | "stale";

export interface CollectionDiagnostics {
  result: CollectionResult;
  consecutive_failures?: number;
  persistence_error?: string | null;
  collection_id?: string | null;
  last_attempt_at: number | null;
  last_success_at: number | null;
  next_poll_at: number | null;
  duration_ms: number | null;
  reason: string | null;
  paused: boolean;
  in_progress: boolean;
  restored?: boolean;
  stale_after_at: number | null;
}

export type BusinessMetricRole = "withdrawable_cny" | "month_new_users" | "coin_balance" | "coin_alert_balance" | "expiring_soon" | "need_visit";
export type AgencyTrendRole = "balance" | "registrations" | "volume" | "earnings" | "expiring" | "followups";

export interface SiteCheckDetail {
  url: string;
  status: ModuleStatus;
  result_key?: string;
  http_status_key?: string;
  latency_key?: string;
}

export interface ModuleDetail {
  metrics: MetricItem[];
  chart_series_keys: string[];
  raw_error: string | null;
  collection?: CollectionDiagnostics | null;
  features?: string[];
  business_metrics?: Partial<Record<BusinessMetricRole, string | string[]>> | null;
  trend_series?: Partial<Record<AgencyTrendRole, string | string[]>> | null;
  site_check?: SiteCheckDetail | null;
}

export interface ModuleAction {
  id: string;
  label: string;
  input_type: ActionInputType;
  placeholder: string | null;
}

export interface SummaryModuleSnapshot {
  module_id: string;
  category: ModuleCategory;
  name: string;
  status: ModuleStatus;
  updated_at: number;
  poll_interval_sec: number;
  muted_until: number | null;
  summary: ModuleSummary;
}

export interface ModuleSnapshot extends SummaryModuleSnapshot {
  parent_server_id?: string | null;
  detail: ModuleDetail;
  actions: ModuleAction[];
}

export interface AgencyBreakdownItem {
  module_id: string;
  name: string;
  cny_withdrawable: number | null;
  month_new_users: number | null;
}

export interface GlobalStats {
  server_ok: number;
  server_online?: number;
  server_total: number;
  website_ok: number;
  website_total: number;
  agency_ok: number;
  agency_collected_ok?: number;
  agency_total: number;
  agency_configured_total?: number;
  finance_configured_total?: number;
  server_sites_ok?: number;
  server_sites_total?: number;
  agency_balance_total: number;
  cny_withdrawable_total?: number;
  cny_withdrawable_source_count?: number;
  coin_balance_total?: number;
  month_new_users_total?: number;
  agency_breakdown?: AgencyBreakdownItem[];
  pending_todo_count?: number;
  expiring_soon_total?: number;
  need_visit_total?: number;
  auth_expired_count?: number;
  alert_count: number;
  total_modules: number;
  healthy_modules: number;
  global_muted_until: number | null;
}

export interface AlertEvent {
  id: number | null;
  module_id: string;
  category: ModuleCategory;
  level: AlertLevel;
  fingerprint: string;
  message: string;
  created_at: number;
  acked_at: number | null;
}

export interface Incident {
  id: number;
  module_id: string;
  category: ModuleCategory;
  fingerprint: string;
  level: AlertLevel;
  message: string;
  first_seen_at: number;
  last_seen_at: number;
  occurrences: number;
  resolved_at: number | null;
  dismissed_at: number | null;
}

export interface IncidentInterval {
  incident: Incident;
  start_at: number;
  end_at: number | null;
  metric_keys: string[];
}

export interface IncidentWindow {
  start_at: number;
  end_at: number;
  intervals: IncidentInterval[];
}

export interface SnapshotResponse<T = ModuleSnapshot> {
  modules: T[];
  global_stats: GlobalStats;
}

export interface HistoryPoint {
  numeric_value: number | null;
  status: ModuleStatus;
  recorded_at: number;
  break_before?: boolean;
}

export interface DailyReportData {
  generated_at: number;
  cny_withdrawable_total: number | null;
  coin_balance_total: number;
  month_new_users_total: number;
  pending_todo_count: number;
  expiring_soon_total: number;
  need_visit_total: number;
  auth_expired_count: number;
  server_online: number;
  server_total: number;
  agency_ok: number;
  agency_collected_ok?: number;
  agency_configured_total: number;
  website_ok: number;
  website_total: number;
  today_alert_count: number;
  server_alert_count: number;
  business_rows: { platform: string; metric: string; value: string }[];
  finance_rows?: {
    platform: string;
    gateway_balance: string;
    today_recharge: string;
    month_recharge: string;
    yesterday_recharge: string;
    difference: string;
    today_sample: string;
    yesterday_sample: string;
  }[];
  incidents: { created_at: number; platform: string; message: string }[];
}

export interface DailyReportPreview {
  date: string;
  text: string;
  can_send: boolean;
  already_sent: boolean;
  webhook_count: number;
  report?: DailyReportData;
}

export interface DailyReportSendResult {
  ok: boolean;
  sent_count: number;
  already_sent: boolean;
  message: string;
}

export interface ActionResult {
  ok: boolean;
  message: string;
  [key: string]: unknown;
}

export interface DesktopNotificationEvent {
  title: string;
  body: string;
  level: AlertLevel;
  module_id: string;
  created_at: number;
}

export type WsMessage =
  | {
      type: "initial_snapshot";
      modules: ModuleSnapshot[] | SummaryModuleSnapshot[];
      global_stats: GlobalStats;
      active_collections?: Record<string, string>;
    }
  | {
      type: "snapshot_update";
      collection_id?: string;
      module: ModuleSnapshot | SummaryModuleSnapshot;
      global_stats: GlobalStats;
      alert?: AlertEvent;
      alerts?: AlertEvent[];
      incidents?: Incident[];
      incident_intervals_changed?: boolean;
    }
  | {
      type: "collection_started";
      module_id: string;
      collection_id: string;
      attempted_at: number;
    }
  | {
      type: "global_stats_update";
      global_stats: GlobalStats;
    }
  | {
      type: "incidents_cleared";
      cleared_through_id: number;
    }
  | {
      type: "desktop_notify";
      notification: DesktopNotificationEvent;
    }
  | {
      type: "pong";
    };
