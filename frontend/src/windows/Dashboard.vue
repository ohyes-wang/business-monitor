<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import { invoke, isTauri } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import ActionDialog from "../components/ActionDialog.vue";
import { statusLabels } from "../services/statusLabels";
import { useCollectionFeedback } from "../services/collectionFeedback";
import { financeComplete, financePartialReason } from "../services/platformFinance";
import AgencyKpiBreakdown from "../components/AgencyKpiBreakdown.vue";
import AgencyLedger from "../components/AgencyLedger.vue";
import AgencyOverviewTrend from "../components/AgencyOverviewTrend.vue";
import CollectionTopology from "../components/CollectionTopology.vue";
import DailyReportDialog from "../components/DailyReportDialog.vue";
import PluginManager from "../components/PluginManager.vue";
import DismissAlertButton from "../components/DismissAlertButton.vue";
import FinancePlatformRows from "../components/FinancePlatformRows.vue";
import IncidentCenter from "../components/IncidentCenter.vue";
import { useIncidentTimeline } from "../services/incidentTimeline";
import { drawerMetrics, formatDrawerMetric, isDrawerMetricVisible, safeDrawerText } from "../services/moduleDrawer";
import ModuleDrawer from "../components/ModuleDrawer.vue";
import { dashboardFeatures, type DashboardFeature } from "../features/dashboardFeatures";
import TrendChart from "../components/TrendChart.vue";
import { useAgencyHistory } from "../services/agencyHistory";
import { useSelectedHistory } from "../services/selectedHistory";
import { usePlotHistory, usePlotPrecision, type PlotQuery } from "../services/plotHistory";
import type { CounterPolicy } from "../services/metricHistory";
import {
  agencyBalanceTrend, agencyTrendHistory, agencyTrendOptions, getAgencyTrendSeries,
  readAgencyTrendChoices, saveAgencyTrendChoices,
} from "../services/agencyTrend";
import {
  ackAlert,
  clearIncidentRecords,
  executeModuleAction,
  fetchAlerts,
  fetchDetailSnapshot,
  fetchIncidents,
  setSystemMute,
  triggerPollAll,
  WsChannelClient,
  type WsConnectionState,
} from "../services/client";
import { calculateDailyNet, getDailyCounterPolicy, historyPeriods, type HistoryHours, type HistoryMode } from "../services/metricHistory";
import { financeCalendar, financeFields, isPlatformFinanceModule, readPlatformFinanceMetrics } from "../services/platformFinance";
import { readModuleSiteChecks, readServerSiteChecks, readWebsiteCheck } from "../services/serverSites";
import type {
  AlertEvent,
  GlobalStats,
  HistoryPoint,
  Incident,
  ModuleAction,
  ModuleSnapshot,
  WsMessage,
} from "../types/contract";

interface VisibilityPayload {
  visible: boolean;
  module_id?: string | null;
}

const isVisible = ref(false);
const wsState = ref<WsConnectionState>("disconnected");
const modules = ref<Record<string, ModuleSnapshot>>({});
const globalStats = ref<GlobalStats>({
  server_ok: 0,
  server_total: 0,
  website_ok: 0,
  website_total: 0,
  agency_ok: 0,
  agency_total: 0,
  agency_balance_total: 0,
  alert_count: 0,
  total_modules: 0,
  healthy_modules: 0,
  global_muted_until: null,
});
const alerts = ref<AlertEvent[]>([]);
const alertFilter = ref<"all" | "unread">("all");
const incidents = ref<Incident[]>([]);
const clearedThroughId = ref(0);
const centerIncidents = computed(() => incidents.value.filter(({ id }) => id > clearedThroughId.value));
const clearingRecords = ref(false);
const clearRecordsFeedback = ref<{ text: string; error: boolean }>();
const openedIncident = ref<Incident | null>(null);
const diagnosticIncident = computed(() => {
  const opened = openedIncident.value;
  return opened ? incidents.value.find(({ id }) => id === opened.id) ?? opened : null;
});
const incidentOpen = ref(false);
const incidentLoading = ref(false);
const incidentFailed = ref(false);
const dismissingAll = ref(false);
const dismissAllError = ref("");
const searchQuery = ref("");
const moduleFilters = [
  { value: "all", label: "全部" },
  { value: "abnormal", label: "仅看异常" },
  { value: "auth_expired", label: "凭证失效" },
] as const;
const moduleFilter = ref<typeof moduleFilters[number]["value"]>("all");
const selectedModuleId = ref<string | null>(null);
const selectedMetricKey = ref<string>("");
const selectedHistory = useSelectedHistory();
const hasVisibleSnapshot = ref(false);
const historyHours = ref<HistoryHours>(24);
const { timeline: incidentWindow, failed: incidentWindowFailed, refresh: refreshTimeline, advance: advanceTimeline } =
  useIncidentTimeline(isVisible, selectedModuleId, historyHours);
const historyMode = ref<HistoryMode>("raw");
const agencyTrendChoices = ref(readAgencyTrendChoices());
const recentAgencyHistory = useAgencyHistory();
const longHistory = usePlotHistory();
const plotPanel = ref<HTMLElement | null>(null);
const plotLimit = usePlotPrecision(plotPanel, isVisible);
const drawerLimit = ref(0);
const reportVisible = ref(false);
const activeFeature = shallowRef<{ definition: DashboardFeature; moduleId?: string; view?: string }>();
const activeFeatureModule = computed(() => {
  const id = activeFeature.value?.moduleId;
  return id ? modules.value[id] : undefined;
});
const featureModuleIds = computed(() => {
  const capability = activeFeature.value?.definition.module;
  return capability ? Object.values(modules.value).filter(capability.supports).map(({ module_id }) => module_id) : [];
});
const drawerVisible = ref(false);
const drawerDock = ref<HTMLElement>();
const pluginManagerVisible = ref(false);
const toolsMenu = ref<HTMLDetailsElement>();
const metricsDialog = ref<HTMLDialogElement>();
const metricsExpanded = ref(false);
let drawerActivator: HTMLElement | null = null;
const busyActions = ref<Record<string, string | undefined>>({});
const drawerMessages = ref<Record<string, { text: string; error: boolean } | undefined>>({});
const refreshing = ref(false);
const refreshError = ref("");

const dialogVisible = ref(false);
const dialogModule = ref<ModuleSnapshot | null>(null);
const dialogAction = ref<ModuleAction | null>(null);
const dialogSubmitting = ref(false);
const dialogError = ref("");

let detailClient: WsChannelClient | null = null;
let initialDataRequest = 0;
let incidentRequest = 0;
let incidentsLoaded = false;
let visibilityRequest = 0;
let snapshotRevision = 0;
let unlistenVisibility: UnlistenFn | null = null;
let unlistenBackendStatus: UnlistenFn | null = null;
const backendStatus = ref<"starting" | "ready" | "reconnecting" | "failed">("starting");
const backendMessage = ref("");

const statusPriority: Record<string, number> = {
  auth_expired: 0,
  error: 1,
  warn: 2,
  stale: 3,
  ok: 4,
};
const feedback = useCollectionFeedback();
const collectionFeedback = feedback.active;
const activePolls = ref<Record<string, string | undefined>>({});
const activeAttempts = ref<Record<string, number | undefined>>({});
const restoredCount = computed(() => Object.values(modules.value).filter((m) => m.detail.collection?.restored).length);
const changedAmounts = computed(() => new Set(Object.values(collectionFeedback.value).flatMap((pulse) => pulse?.amounts ?? [])));
let receivedInitial = false;
let refillHistoryOnConnect = false;
const connectionLabels: Record<WsConnectionState, string> = {
  connected: "实时采集", connecting: "正在连接", disconnected: "采集已断开", reconnecting: "正在重连",
};
const filteredModules = computed(() => {
  const q = searchQuery.value.trim().toLowerCase();
  return Object.values(modules.value)
    .filter((m) => {
      if (moduleFilter.value === "abnormal" && m.status === "ok") return false;
      if (moduleFilter.value === "auth_expired" && m.status !== "auth_expired") return false;
      if (!q) return true;
      return (
        m.name.toLowerCase().includes(q) ||
        m.module_id.toLowerCase().includes(q) ||
        m.category.toLowerCase().includes(q)
      );
    });
});

const agencyModules = computed(() => filteredModules.value.filter((m) => m.category === "agency"));
const agencyConfiguredTotal = computed(
  () => globalStats.value.agency_configured_total ?? globalStats.value.agency_total
);
const agencyCollectedOk = computed(() => globalStats.value.agency_collected_ok ?? Object.values(modules.value)
  .filter((module) => module.category === "agency" && (module.status === "ok" || module.status === "warn")).length);
const moduleNames = computed(() => Object.fromEntries(Object.values(modules.value).map((module) => [module.module_id, module.name])));

const numberFormatter = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const currencyFormatter = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" });
const timeFormatter = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

function formatKpi(value: number | undefined, formatter = numberFormatter): string {
  return value !== undefined && Number.isFinite(value) ? formatter.format(value) : "—";
}

const withdrawableTotal = computed(() => formatKpi(globalStats.value.cny_withdrawable_source_count === 0
  ? undefined : globalStats.value.cny_withdrawable_total, currencyFormatter));
const newUsersTotal = computed(() => formatKpi(globalStats.value.month_new_users_total));
const withdrawableRows = computed(() => (globalStats.value.agency_breakdown ?? []).map((row) => ({
  id: row.module_id, name: row.name,
  value: row.cny_withdrawable == null && modules.value[row.module_id]?.summary.alert_fingerprint === "agency_metrics_partial"
    ? "— 本轮缺数" : formatKpi(row.cny_withdrawable ?? undefined, currencyFormatter),
  unavailable: row.cny_withdrawable == null,
})));
const newUsersRows = computed(() => (globalStats.value.agency_breakdown ?? []).map((row) => ({
  id: row.module_id, name: row.name,
  value: row.month_new_users == null ? "—" : `${formatKpi(row.month_new_users)} 人`,
  unavailable: row.month_new_users == null,
})));

const serverModules = computed(() => filteredModules.value.filter((m) => m.category === "server"));
const serverOrder = computed(() => Object.values(modules.value).filter((m) => m.category === "server").map((m) => m.module_id));
const financeModules = computed(() => Object.values(modules.value).filter(isPlatformFinanceModule)
  .sort((a, b) => a.module_id.localeCompare(b.module_id)));
const topologyWebsites = computed(() => filteredModules.value.filter((m) => m.category === "website" && m.detail.site_check));
const websiteModules = computed(() => filteredModules.value.filter((m) =>
  (m.category === "website" && !m.detail.site_check) || (m.category === "custom" && !isPlatformFinanceModule(m)))
  .sort((a, b) => statusPriority[a.status] - statusPriority[b.status] || a.module_id.localeCompare(b.module_id)));
const financeDate = ref(financeCalendar(Date.now()).date);
const financeConfigured = computed(() => globalStats.value.finance_configured_total ?? financeModules.value.length);
const incompleteFinance = computed(() => financeModules.value.filter((m) => !financeComplete(m, financeDate.value)));
const issueTitles = { collection: "代理采集异常", business: "代理业务异常", finance: "自营采集不完整",
  nodes: "节点未在线", sites: "站点探测异常", all: "异常模块" };
type IssueGroup = keyof typeof issueTitles;
const issueGroup = ref<IssueGroup>("all");
const issueDialog = ref<HTMLDialogElement>();
const waitingForFirst = computed(() => {
  const samples = Object.values(modules.value);
  if (issueGroup.value === "finance") return financeConfigured.value > financeModules.value.length;
  if (issueGroup.value === "nodes") return globalStats.value.server_total > samples.filter((m) => m.category === "server").length;
  if (issueGroup.value === "sites") return websiteCoverage.value.total >
    samples.filter((m) => m.category === "website").length + samples.flatMap(readServerSiteChecks).length;
  return issueGroup.value !== "all" && agencyConfiguredTotal.value > samples.filter((m) => m.category === "agency").length;
});
function affected(group: IssueGroup) {
  if (group === "finance") return incompleteFinance.value;
  if (group === "nodes") return Object.values(modules.value).filter((m) =>
    m.category === "server" && m.status !== "ok" && m.status !== "warn");
  if (group === "sites") return Object.values(modules.value).filter((m) =>
    (m.category === "website" && m.status !== "ok") || readServerSiteChecks(m).some((site) => site.status !== "ok"));
  return Object.values(modules.value).filter((m) => m.status !== "ok" &&
    (group === "all" || (m.category === "agency" && (group === "business" || m.status !== "warn"))));
}
function inspectIssues(group: IssueGroup) {
  const items = affected(group);
  if (items.length === 1) { inspectModule(items[0].module_id); return; }
  issueGroup.value = group;
  issueDialog.value?.showModal();
}
function issueReason(m: ModuleSnapshot) {
  const reason = isPlatformFinanceModule(m) && financePartialReason(m, readPlatformFinanceMetrics(m, financeDate.value));
  return reason || m.detail.collection?.reason || m.summary.alert_msg || statusLabels[m.status];
}
watch([isVisible, () => financeModules.value.length > 0], ([visible, hasFinance], _, onCleanup) => {
  if (!visible || !hasFinance) return;
  let timer: number;
  function updateDate() {
    const { date, nextDayInMs } = financeCalendar(Date.now());
    financeDate.value = date;
    timer = window.setTimeout(updateDate, nextDayInMs);
  }
  updateDate();
  onCleanup(() => window.clearTimeout(timer));
});
const dismissibleModules = computed(() => Object.values(modules.value).flatMap((module) => {
  const key = module.summary.alert_key;
  return key && !module.summary.alert_dismissed ? [{ id: module.module_id, key }] : [];
}));
const websiteCoverage = computed(() => {
  const stats = globalStats.value;
  if (stats.server_sites_total !== undefined && stats.server_sites_ok !== undefined) {
    return { ok: stats.website_ok + stats.server_sites_ok, total: stats.website_total + stats.server_sites_total };
  }
  const sites = Object.values(modules.value).flatMap(readServerSiteChecks);
  return {
    ok: globalStats.value.website_ok + sites.filter((site) => site.status === "ok").length,
    total: globalStats.value.website_total + sites.length,
  };
});
const latestUpdated = computed(() => Math.max(0, ...Object.values(modules.value).map((module) => module.updated_at)));
const serverInterval = computed(() => {
  const intervals = new Set(Object.values(modules.value).filter((module) => module.category === "server").map((module) => module.poll_interval_sec));
  return intervals.size === 1 ? [...intervals][0] : undefined;
});

const exampleModuleIds = new Set(["mock_server_01", "mock_website_01", "mock_agency_01"]);
const filteredAlerts = computed(() =>
  alerts.value.filter((alert) => {
    // 移除示例模块后，旧的示例告警从近期流水隐藏，历史数据仍保存在数据库。
    if (exampleModuleIds.has(alert.module_id) && !modules.value[alert.module_id]) {
      return false;
    }
    return alertFilter.value !== "unread" || !alert.acked_at;
  })
);

const selectedModule = computed(() => {
  if (!selectedModuleId.value) return null;
  return modules.value[selectedModuleId.value] || null;
});
const drawerOpen = computed(() => Boolean(drawerVisible.value && selectedModule.value));
const { timeline: drawerIncidentWindow } = useIncidentTimeline(
  computed(() => isVisible.value && drawerOpen.value), selectedModuleId, ref(720),
);
const drawerIncidents = computed(() => {
  const id = selectedModuleId.value;
  const events = new Map<number, Incident>();
  for (const event of drawerIncidentWindow.value?.intervals ?? []) {
    if (event.incident.module_id === id) events.set(event.incident.id, event.incident);
  }
  for (const event of incidents.value) {
    if (event.module_id === id) events.set(event.id, event);
  }
  return [...events.values()].sort((a, b) =>
    (b.resolved_at ?? b.last_seen_at) - (a.resolved_at ?? a.last_seen_at) || b.id - a.id,
  ).slice(0, 5);
});
const expandedMetrics = computed(() => selectedModule.value ? drawerMetrics(selectedModule.value, financeDate.value) : []);
const selectedAgency = computed(() => selectedModule.value?.category === "agency" ? selectedModule.value : null);
watch([hasVisibleSnapshot, () => selectedModule.value?.module_id, () => selectedModule.value?.category, selectedMetricKey, historyHours],
  ([ready, id, category, key, hours]) => {
    if (ready && id && category !== "agency" && key && hours === 24) void selectedHistory.select(id, key);
    else selectedHistory.clear();
  });
function plotQuery(keys: string[], policy?: CounterPolicy): PlotQuery {
  return { moduleId: selectedModuleId.value ?? "", keys, hours: historyHours.value, limit: plotLimit.value, policy };
}
const agencyOverviewDefinitions = computed(() => {
  const module = selectedAgency.value;
  if (!module || !agencyTrendChoices.value.length) return [];
  const supported = getAgencyTrendSeries(module, agencyTrendChoices.value);
  const enabled = agencyTrendOptions.filter(({ id }) => agencyTrendChoices.value.includes(id));
  return [agencyBalanceTrend, ...enabled].map((style) => {
    const series = supported.find((entry) => entry.style.id === style.id);
    const policy = series?.keys.length === 1 ? getDailyCounterPolicy(module, series.keys[0]) : undefined;
    return { style, series, policy };
  });
});
const showAgencyOverview = computed(() => agencyOverviewDefinitions.value.length > 0);
const agencyDailyAvailable = computed(() => agencyOverviewDefinitions.value.some(({ policy }) => policy));
const agencyDailyMode = computed(() => agencyDailyAvailable.value && historyMode.value === "daily");
const displayedAgencyDefinitions = computed(() => agencyOverviewDefinitions.value.filter(({ policy }) => !agencyDailyMode.value || policy));
const agencyOverviewKeys = computed(() => new Set(displayedAgencyDefinitions.value.flatMap(({ series }) => series?.keys ?? [])));
const agencyOverviewSeries = computed(() => {
  const module = selectedAgency.value;
  if (!module) return [];
  return displayedAgencyDefinitions.value.map(({ style, series, policy }) => {
    const plot = series && historyHours.value > 24
      ? longHistory.read(plotQuery(series.keys, agencyDailyMode.value ? policy : undefined)) : undefined;
    const raw = series && historyHours.value === 24 ? agencyTrendHistory(series, (key) => recentAgencyHistory.read(module.module_id, key)) : [];
    return {
      id: style.id, keys: series?.keys ?? [], color: style.color, dash: style.dash, label: series?.label ?? style.label, unit: series?.unit ?? "",
      points: plot?.points ?? (agencyDailyMode.value && policy ? calculateDailyNet(raw, policy) : raw),
      sampleCount: plot?.count, unavailable: !series,
    };
  });
});
const agencyOverviewLoading = computed(() => {
  const module = selectedAgency.value;
  if (historyHours.value > 24) return displayedAgencyDefinitions.value.some(({ series, policy }) =>
    series && longHistory.read(plotQuery(series.keys, agencyDailyMode.value ? policy : undefined))?.loading);
  return !!module && [...agencyOverviewKeys.value].some((key) => recentAgencyHistory.loading(module.module_id, key));
});

watch([isVisible, agencyModules, agencyTrendChoices], ([visible, available, choices]) => {
  if (!visible) return;
  for (const module of available) {
    const keys = new Set(getAgencyTrendSeries(module, choices).flatMap(({ keys }) => keys));
    recentAgencyHistory.sync(module, keys, 24);
  }
});
watch([isVisible, selectedAgency, selectedMetricKey, historyHours, showAgencyOverview, agencyOverviewKeys, drawerVisible],
  ([visible, module, metric, hours, overlay, overlayKeys, drawer]) => {
    if (!visible || !module || hours !== 24) return;
    const keys = new Set(overlayKeys);
    if ((!overlay || drawer) && metric) keys.add(metric);
    recentAgencyHistory.sync(module, keys, hours);
  });

const selectedMetric = computed(() => {
  const module = selectedModule.value;
  if (!module) return;
  const metrics = isPlatformFinanceModule(module) ? readPlatformFinanceMetrics(module, financeDate.value) : module.detail.metrics;
  return metrics.find((metric) => metric.key === selectedMetricKey.value);
});
const selectedSite = computed(() => selectedModule.value && readModuleSiteChecks(selectedModule.value)
  .find((check) => check.latencyKey === selectedMetricKey.value));
const selectedStatus = computed(() => selectedSite.value?.status ?? selectedModule.value?.status);
const canShowAlert = computed(() => Boolean(
  selectedModule.value && selectedStatus.value && selectedStatus.value !== "ok" &&
  !selectedModule.value.summary.alert_dismissed &&
  (selectedModule.value.summary.alert_key || selectedModule.value.summary.alert_msg || selectedSite.value?.result),
));
const chartTitle = computed(() => {
  const module = selectedModule.value;
  if (!module) return "历史趋势";
  if (showAgencyOverview.value) return `${module.name} · ${agencyDailyMode.value ? "日净增量" : "指标趋势"}`;
  const site = selectedSite.value;
  const name = site ? (site.id === "main" ? site.host || site.label : site.label) : module.name;
  const series = site ? "响应耗时" : selectedMetric.value?.label || "历史趋势";
  const suffix = dailyMode.value ? "日净增量" : "";
  return `${name} · ${series}${suffix}`;
});
const dailyPolicy = computed(() => getDailyCounterPolicy(selectedModule.value, selectedMetricKey.value));
const dailyMode = computed(() => Boolean(dailyPolicy.value && historyMode.value === "daily"));
const selectedPlotQuery = computed(() => plotQuery([selectedMetricKey.value], dailyMode.value ? dailyPolicy.value : undefined));
const drawerPlotQuery = computed(() => ({ ...selectedPlotQuery.value, limit: drawerLimit.value }));
const longQueries = computed(() => {
  if (!hasVisibleSnapshot.value || !selectedModule.value || historyHours.value === 24) return [];
  const queries = displayedAgencyDefinitions.value.flatMap(({ series, policy }) =>
    series ? [plotQuery(series.keys, agencyDailyMode.value ? policy : undefined)] : []);
  if (!showAgencyOverview.value && selectedMetricKey.value) queries.push(selectedPlotQuery.value);
  if (drawerVisible.value && selectedMetricKey.value) queries.push(drawerPlotQuery.value);
  return queries.filter(query => query.limit > 0);
});
const plotRevision = computed(() => selectedModule.value?.detail.collection?.collection_id ?? selectedModule.value?.updated_at ?? 0);
watch([longQueries, plotRevision], ([queries, revision]) => {
  void longHistory.sync(queries, revision);
});
const selectedPlot = computed(() => historyHours.value > 24 ? longHistory.read(selectedPlotQuery.value) : undefined);
const drawerPlot = computed(() => historyHours.value > 24 ? longHistory.read(drawerPlotQuery.value) : undefined);
const selectedHistoryLoading = computed(() => historyHours.value > 24 ? !!selectedPlot.value?.loading : selectedAgency.value
  ? recentAgencyHistory.loading(selectedAgency.value.module_id, selectedMetricKey.value)
  : selectedHistory.loading.value);
function chartHistory(plotPoints?: HistoryPoint[]): HistoryPoint[] {
  if (selectedAgency.value && historyHours.value === 24) return recentAgencyHistory.read(selectedAgency.value.module_id, selectedMetricKey.value);
  const site = selectedSite.value;
  const sampleTime = selectedModule.value?.updated_at;
  const points = historyHours.value > 24 ? plotPoints ?? [] : selectedHistory.points.value;
  if (!site || !sampleTime || (site.status !== "warn" && site.status !== "error")) return points;
  const last = points[points.length - 1];
  if (last && (last.recorded_at > sampleTime || (last.recorded_at === sampleTime && last.status === site.status))) return points;
  // The historical store keeps numeric samples. A current failed probe may have no latency.
  const previous = last?.recorded_at === sampleTime ? points.slice(0, -1) : points;
  return [...previous, { recorded_at: sampleTime, numeric_value: site.latency?.numeric_value ?? null, status: site.status }];
}
const chartPoints = computed(() => {
  const points = chartHistory(selectedPlot.value?.points);
  return historyHours.value === 24 && dailyMode.value && dailyPolicy.value ? calculateDailyNet(points, dailyPolicy.value) : points;
});
const drawerPoints = computed(() => historyHours.value === 24 ? chartPoints.value : chartHistory(drawerPlot.value?.points));
const selectedInfo = computed(() => {
  const module = selectedModule.value;
  if (!module) return "";
  if (selectedSite.value) {
    const site = selectedSite.value;
    const reason = module.summary.alert_dismissed ? undefined : site.result?.value;
    const http = site.httpStatus?.value;
    const metricValues = site.status === "stale"
      ? ["最近检测数据已陈旧"]
      : [http && !reason?.includes(http) ? http : undefined, reason, site.latency?.value]
        .filter((value) => value && value !== "—");
    return [site.host, ...metricValues].filter(Boolean).join(" · ");
  }
  if (canShowAlert.value && module.summary.alert_msg) return module.summary.alert_msg;
  return [module.summary.badge_label, module.summary.badge_value].filter(Boolean).join(" ");
});

const isGlobalMuted = computed(() => {
  return Boolean(
    globalStats.value.global_muted_until && globalStats.value.global_muted_until * 1000 > Date.now()
  );
});

function mergeAlerts(incoming: AlertEvent[]) {
  const merged = new Map<number | string, AlertEvent>();
  for (const alert of [...alerts.value, ...incoming]) {
    const key = alert.id ?? `${alert.module_id}:${alert.fingerprint}:${alert.created_at}`;
    const ackedAt = alert.acked_at ?? merged.get(key)?.acked_at ?? null;
    merged.set(key, { ...alert, acked_at: ackedAt });
  }
  alerts.value = [...merged.values()]
    .sort((a, b) => b.created_at - a.created_at || (b.id ?? 0) - (a.id ?? 0))
    .slice(0, 100);
}

function mergeIncidents(incoming: Incident[]) {
  const merged = new Map(incidents.value.map((incident) => [incident.id, incident]));
  for (const incident of incoming) {
    const prior = merged.get(incident.id);
    if (!prior) {
      merged.set(incident.id, incident);
      continue;
    }
    const newest = incident.occurrences >= prior.occurrences ? incident : prior;
    merged.set(incident.id, {
      ...newest,
      dismissed_at: incident.dismissed_at ?? prior.dismissed_at,
      resolved_at: incident.resolved_at ?? prior.resolved_at,
    });
  }
  incidents.value = [...merged.values()].sort((left, right) =>
    Number(left.id <= clearedThroughId.value) - Number(right.id <= clearedThroughId.value) ||
    Number(left.resolved_at !== null) - Number(right.resolved_at !== null) ||
    (right.resolved_at ?? right.first_seen_at) - (left.resolved_at ?? left.first_seen_at) || right.id - left.id
  ).slice(0, 100);
}

async function loadIncidents() {
  if (!isVisible.value || incidentLoading.value) return;
  const request = ++incidentRequest;
  incidentLoading.value = true;
  incidentFailed.value = false;
  try {
    const result = await fetchIncidents();
    if (request !== incidentRequest || !isVisible.value) return;
    clearedThroughId.value = Math.max(clearedThroughId.value, result.cleared_through_id ?? 0);
    mergeIncidents(result.incidents);
    incidentsLoaded = true;
  } catch {
    if (request === incidentRequest) incidentFailed.value = true;
  } finally {
    if (request === incidentRequest) incidentLoading.value = false;
  }
}

function setIncidentOpen(open: boolean) {
  incidentOpen.value = open;
  if (open && (!incidentsLoaded || wsState.value !== "connected")) void loadIncidents();
}

async function handleClearRecords() {
  if (!isVisible.value || clearingRecords.value || !centerIncidents.value.length) return;
  const request = visibilityRequest;
  clearingRecords.value = true;
  clearRecordsFeedback.value = undefined;
  try {
    const { cleared_through_id: cleared } = await clearIncidentRecords();
    clearedThroughId.value = Math.max(clearedThroughId.value, cleared);
    if (request === visibilityRequest) {
      clearRecordsFeedback.value = { text: "已清除事件列表，告警流水已保留。", error: false };
    }
  } catch {
    if (request === visibilityRequest) clearRecordsFeedback.value = { text: "清除记录请求失败，请重试。", error: true };
  } finally {
    clearingRecords.value = false;
  }
}

async function inspectIncident(incident: Incident) {
  const module = modules.value[incident.module_id];
  if (!module) return;
  setIncidentOpen(false);
  await nextTick();
  if (!isVisible.value) return;
  const site = readWebsiteCheck(module) ??
    readServerSiteChecks(module).find((check) => `site_${check.id}_failed` === incident.fingerprint);
  if (site) selectModule(module.module_id, site.latencyKey);
  inspectModule(module.module_id, incident);
}

function markAlertDismissed(moduleId: string, alertKey: string) {
  const current = modules.value[moduleId];
  if (current?.summary.alert_key !== alertKey) return;
  current.summary.alert_dismissed = true;
  snapshotRevision += 1;
}

function handleAlertDismissed(moduleId: string, alertKey: string) {
  markAlertDismissed(moduleId, alertKey);
  if (wsState.value !== "connected") void loadIncidents();
}

async function handleDismissAll() {
  const targets = dismissibleModules.value;
  if (!isVisible.value || dismissingAll.value || !targets.length) return;
  dismissingAll.value = true;
  dismissAllError.value = "";
  const request = visibilityRequest;
  try {
    const results = await Promise.allSettled(targets.map(({ id, key }) => executeModuleAction(id, "dismiss_alert", { key })));
    if (request !== visibilityRequest || !isVisible.value) return;
    let failed = 0;
    results.forEach((result, index) => {
      if (result.status === "fulfilled" && result.value.ok) markAlertDismissed(targets[index].id, targets[index].key);
      else failed += 1;
    });
    if (failed) dismissAllError.value = `${failed} 条提示未能关闭，请重试。`;
    if (wsState.value !== "connected") void loadIncidents();
  } finally {
    dismissingAll.value = false;
  }
}

function applyFullSnapshot(snapshots: ModuleSnapshot[], stats: GlobalStats, reconnected = false) {
  const previous = hasVisibleSnapshot.value ? selectedModule.value : null;
  modules.value = Object.fromEntries(snapshots.map((module) => [module.module_id, module]));
  globalStats.value = stats;
  hasVisibleSnapshot.value = true;
  ensureSelection();
  const current = selectedModule.value;
  if (historyHours.value !== 24 || !current || current.category === "agency" || previous?.module_id !== current.module_id) return;
  // A full snapshot can skip completed polls. Reconcile from SQLite instead of inferring those samples.
  if (reconnected || previous.updated_at !== current.updated_at ||
      previous.detail.collection?.collection_id !== current.detail.collection?.collection_id) {
    void selectedHistory.reload();
  }
}

function handleWsMessage(msg: WsMessage) {
  if (!isVisible.value) return;
  if (msg.type === "initial_snapshot") {
    feedback.reset();
    activePolls.value = msg.active_collections ?? {};
    activeAttempts.value = {};
    receivedInitial = true;
    const snapshots = msg.modules as ModuleSnapshot[];
    for (const m of snapshots) {
      if (m.detail.collection?.in_progress && m.detail.collection.last_attempt_at != null) {
        activeAttempts.value[m.module_id] = m.detail.collection.last_attempt_at;
      }
    }
    snapshotRevision += 1;
    applyFullSnapshot(snapshots, msg.global_stats, refillHistoryOnConnect);
    if (refillHistoryOnConnect) {
      refillHistoryOnConnect = false;
      recentAgencyHistory.invalidate();
      longHistory.clear();
    }
    void loadIncidents();
    refreshTimeline();
  } else if (msg.type === "snapshot_update") {
    const mod = msg.module as ModuleSnapshot;
    const previous = modules.value[mod.module_id];
    if (msg.collection_id && activePolls.value[mod.module_id] === msg.collection_id) {
      delete activePolls.value[mod.module_id];
      delete activeAttempts.value[mod.module_id];
    }
    if (receivedInitial && msg.collection_id &&
      !feedback.record(msg.collection_id, previous, mod, financeDate.value, globalStats.value, msg.global_stats)) return;
    modules.value = {
      ...modules.value,
      [mod.module_id]: mod,
    };
    globalStats.value = msg.global_stats;
    snapshotRevision += 1;
    const incoming = msg.alerts ?? (msg.alert ? [msg.alert] : []);
    if (incoming.length) mergeAlerts(incoming);
    if (msg.incidents?.length) mergeIncidents(msg.incidents);
    if (mod.module_id === selectedModuleId.value) {
      void selectedHistory.observe(mod, msg.collection_id);
      if (msg.incidents?.length && msg.incident_intervals_changed !== false) refreshTimeline();
      else advanceTimeline(Math.floor(Date.now() / 1000), msg.incidents);
    }
    if (!selectedModule.value) ensureSelection();
  } else if (msg.type === "collection_started" && receivedInitial) {
    activePolls.value[msg.module_id] = msg.collection_id;
    activeAttempts.value[msg.module_id] = msg.attempted_at;
  } else if (msg.type === "global_stats_update") {
    globalStats.value = msg.global_stats;
    snapshotRevision += 1;
  } else if (msg.type === "incidents_cleared") {
    clearedThroughId.value = Math.max(clearedThroughId.value, msg.cleared_through_id);
  }
}

async function loadInitialData() {
  const request = ++initialDataRequest;
  const revision = snapshotRevision;
  try {
    const [snap, alertRes] = await Promise.all([fetchDetailSnapshot(), fetchAlerts(100)]);
    if (request !== initialDataRequest || !isVisible.value) return;
    if (revision === snapshotRevision) {
      applyFullSnapshot(snap.modules, snap.global_stats);
    }
    mergeAlerts(alertRes.alerts);
  } catch {
    // 交给 WS 重连补充
  }
}

function selectModule(moduleId: string, metricKey?: string) {
  const mod = modules.value[moduleId];
  if (!mod) return;
  const balance = mod.category === "agency" ? getAgencyTrendSeries(mod, []).find(({ style }) => style.id === "balance")?.keys[0] : undefined;
  const metrics = isPlatformFinanceModule(mod) ? financeFields : mod.detail.metrics;
  const availableMetrics = mod.category === "agency"
    ? mod.detail.metrics.filter(({ key, label }) => isDrawerMetricVisible(mod, key, label)) : metrics;
  const declaredKey = mod.category === "agency"
    ? mod.detail.chart_series_keys.find((key) => isDrawerMetricVisible(mod, key)) : mod.detail.chart_series_keys[0];
  const key = metricKey && availableMetrics.some((metric) => metric.key === metricKey)
    ? metricKey : balance || declaredKey || availableMetrics[0]?.key || "";
  if (selectedModuleId.value === moduleId && selectedMetricKey.value === key) return;
  selectedModuleId.value = moduleId;
  selectedMetricKey.value = key;
  historyMode.value = "raw";
}

function ensureSelection() {
  if (selectedModule.value) return;
  const available = Object.values(modules.value);
  for (const module of available) {
    const failedSite = readModuleSiteChecks(module).find((site) => site.status === "warn" || site.status === "error");
    if (failedSite && !module.summary.alert_dismissed) {
      selectModule(module.module_id, failedSite.latencyKey);
      return;
    }
  }
  const defaultModule = available.find((module) => module.status !== "ok" && !module.summary.alert_dismissed)
    ?? available.find((module) => module.category === "agency") ?? available[0];
  if (defaultModule) selectModule(defaultModule.module_id);
}

function inspectModule(moduleId: string, incident: Incident | null = null) {
  if (!modules.value[moduleId]) return;
  const focus = document.activeElement;
  if (focus instanceof HTMLElement && focus !== document.body && !drawerDock.value?.contains(focus)) {
    drawerActivator = focus;
  }
  if (selectedModuleId.value !== moduleId) selectModule(moduleId);
  openedIncident.value = incident;
  drawerVisible.value = true;
}

function openDashboardFeature(definition: DashboardFeature) {
  if (isVisible.value) activeFeature.value = { definition };
}

function openModuleFeature(moduleId: string, featureId: string, view: string) {
  const module = modules.value[moduleId];
  const definition = dashboardFeatures.find(({ id }) => id === featureId);
  if (!isVisible.value || !module || !definition?.module?.supports(module)) return;
  if (!drawerOpen.value || selectedModuleId.value !== moduleId) inspectModule(moduleId);
  activeFeature.value = { definition, moduleId, view };
}

function openFeatureModule(moduleId: string, view: string) {
  const id = activeFeature.value?.definition.id;
  if (id) openModuleFeature(moduleId, id, view);
}

function closeFeature() {
  activeFeature.value = undefined;
}

function closeDrawer() {
  const focus = document.activeElement;
  const returnFocus = focus === document.body || drawerDock.value?.contains(focus) ? drawerActivator : null;
  drawerActivator = null;
  metricsDialog.value?.close();
  metricsExpanded.value = false;
  drawerVisible.value = false;
  drawerLimit.value = 0;
  openedIncident.value = null;
  if (returnFocus?.isConnected && isVisible.value) returnFocus.focus({ preventScroll: true });
}

function closeToolsMenu() {
  if (toolsMenu.value) toolsMenu.value.open = false;
}

function openTool(action: () => void) {
  closeToolsMenu();
  toolsMenu.value?.querySelector("summary")?.focus();
  action();
}

function handleDrawerOutside(event: MouseEvent) {
  if (event.target instanceof Node && !toolsMenu.value?.contains(event.target)) closeToolsMenu();
  if (!drawerOpen.value || dialogVisible.value || activeFeature.value || reportVisible.value || incidentOpen.value ||
      issueDialog.value?.open || metricsDialog.value?.open) return;
  const target = event.target;
  if (target instanceof Element && !target.closest(
    ".inspector-dock, button, a, input, select, textarea, label, summary, dialog, svg, [role='button'], [contenteditable]",
  )) closeDrawer();
}

function focusDrawerTrend() {
  plotPanel.value?.scrollIntoView({ block: "nearest" });
  document.getElementById("dashboard-trend-heading")?.focus({ preventScroll: true });
}

async function openExpandedMetrics() {
  metricsExpanded.value = true;
  await nextTick();
  if (metricsExpanded.value && drawerOpen.value && !metricsDialog.value?.open) metricsDialog.value?.showModal();
}

function inspectTopology(moduleId: string, metricKey?: string) {
  selectModule(moduleId, metricKey);
  inspectModule(moduleId);
}

function handleSelectMetricKey(key: string) {
  if (selectedMetricKey.value === key) return;
  selectedMetricKey.value = key;
  historyMode.value = "raw";
}

function handleSelectHistoryHours(hours: HistoryHours) {
  if (historyHours.value === hours) return;
  historyHours.value = hours;
}

function handleApplyAgencyOverlays(choices: string[]) {
  agencyTrendChoices.value = saveAgencyTrendChoices(choices);
}

function activateDashboard(targetModuleId?: string | null) {
  const request = ++visibilityRequest;
  isVisible.value = true;
  if (!detailClient) {
    detailClient = new WsChannelClient("detail", handleWsMessage, (s) => {
      wsState.value = s;
      if (s === "reconnecting") refillHistoryOnConnect = true;
      if (s !== "connected") {
        receivedInitial = false;
        feedback.reset();
        activePolls.value = {};
        activeAttempts.value = {};
      }
    });
  }
  void detailClient.connect();
  if (targetModuleId && modules.value[targetModuleId]) inspectModule(targetModuleId);
  void loadInitialData().then(() => {
    if (request !== visibilityRequest) return;
    if (!incidentsLoaded && wsState.value !== "connected") void loadIncidents();
    if (targetModuleId && modules.value[targetModuleId]) inspectModule(targetModuleId);
  });
}

function freezeDashboard() {
  closeToolsMenu();
  issueDialog.value?.close();
  receivedInitial = false;
  refillHistoryOnConnect = false;
  feedback.reset();
  isVisible.value = false;
  hasVisibleSnapshot.value = false;
  visibilityRequest += 1;
  initialDataRequest += 1;
  incidentRequest += 1;
  incidentLoading.value = false;
  incidentsLoaded = false;
  dismissAllError.value = "";
  clearRecordsFeedback.value = undefined;
  selectedHistory.clear();
  recentAgencyHistory.clear();
  longHistory.clear();
  detailClient?.disconnect();
  reportVisible.value = false;
  closeFeature();
  incidentOpen.value = false;
  closeDrawer();
  closeActionDialog();
}

async function hideDashboard() {
  try {
    await invoke("hide_dashboard");
  } catch {
    if (!isTauri()) freezeDashboard();
    else if (isVisible.value) refreshError.value = "大屏隐藏失败，请重试。";
  }
}

async function handleTriggerAction(mod: ModuleSnapshot, action: ModuleAction) {
  if (dialogVisible.value || dialogSubmitting.value || busyActions.value[mod.module_id]) return;
  if (action.input_type === "none" && action.id !== "browser_login") {
    const id = mod.module_id;
    const request = visibilityRequest;
    busyActions.value[id] = action.id;
    delete drawerMessages.value[id];
    try {
      const result = await executeModuleAction(id, action.id, {});
      if (request === visibilityRequest) drawerMessages.value[id] = {
        text: safeDrawerText(result.message) || (result.ok ? "操作完成。" : "操作失败，请重试。"),
        error: !result.ok,
      };
    } catch {
      if (request === visibilityRequest) drawerMessages.value[id] = { text: "操作失败，请检查采集连接。", error: true };
    } finally {
      delete busyActions.value[id];
    }
    return;
  }
  dialogModule.value = mod;
  dialogAction.value = action.input_type === "none" ? { ...action, input_type: "confirm" } : action;
  dialogError.value = "";
  dialogVisible.value = true;
}

function closeActionDialog() {
  dialogVisible.value = false;
  dialogModule.value = null;
  dialogAction.value = null;
  dialogError.value = "";
}

async function handleDialogConfirm(payload: Record<string, unknown>) {
  if (!dialogModule.value || !dialogAction.value || dialogSubmitting.value) return;
  dialogError.value = "";
  dialogSubmitting.value = true;
  try {
    const res = await executeModuleAction(dialogModule.value.module_id, dialogAction.value.id, payload);
    if (!dialogVisible.value) return;
    if (res.ok) {
      closeActionDialog();
    } else {
      dialogError.value = safeDrawerText(res.message) || "操作失败，请重试。";
    }
  } catch {
    if (dialogVisible.value) dialogError.value = "提交失败，请稍后重试。";
  } finally {
    dialogSubmitting.value = false;
  }
}

async function handlePollAll() {
  if (refreshing.value) return;
  refreshing.value = true;
  refreshError.value = "";
  try {
    await triggerPollAll();
  } catch {
    refreshError.value = "刷新失败，请检查采集连接";
  } finally {
    refreshing.value = false;
  }
}

async function handleToggleGlobalMute() {
  const duration = isGlobalMuted.value ? 0 : 3600;
  await setSystemMute(duration);
}

async function handleAckAlert(alertId: number | null) {
  if (!alertId) return;
  const res = await ackAlert(alertId);
  if (res.ok) {
    alerts.value = alerts.value.map((a) =>
      a.id === alertId ? { ...a, acked_at: Math.floor(Date.now() / 1000) } : a
    );
  }
}

function handleKeyDown(ev: KeyboardEvent) {
  if (ev.key === "Escape" && toolsMenu.value?.open) {
    ev.preventDefault();
    closeToolsMenu();
    toolsMenu.value.querySelector("summary")?.focus();
    return;
  }
  if (issueDialog.value?.open || metricsDialog.value?.open || dialogVisible.value || pluginManagerVisible.value) return;
  if (ev.defaultPrevented || ev.key !== "Escape" || !isVisible.value || reportVisible.value || incidentOpen.value ||
      document.querySelector("dialog:modal")) return;
  ev.preventDefault();
  if (activeFeature.value) closeFeature();
  else if (drawerVisible.value) closeDrawer();
  else void hideDashboard();
}

onMounted(async () => {
  window.addEventListener("keydown", handleKeyDown);
  try {
    unlistenVisibility = await listen<VisibilityPayload>("dashboard:visibility", (event) => {
      const payload = event.payload;
      if (payload.visible) {
        activateDashboard(payload.module_id);
      } else {
        freezeDashboard();
      }
    });
  } catch {
    activateDashboard(null);
  }
  try {
    unlistenBackendStatus = await listen<{ status?: string; message?: string }>(
      "backend:status",
      (event) => {
        const nextStatus = event.payload?.status;
        if (
          nextStatus === "starting" ||
          nextStatus === "ready" ||
          nextStatus === "reconnecting" ||
          nextStatus === "failed"
        ) {
          backendStatus.value = nextStatus;
        }
        backendMessage.value = event.payload?.message || "";
        // 仅在窗口可见时刷新全量数据，严格遵守隐藏态断开 detail 原则
        if (nextStatus === "ready" && isVisible.value) {
          void loadInitialData();
        }
      }
    );
  } catch {
    // ignore
  }
});

onUnmounted(() => {
  window.removeEventListener("keydown", handleKeyDown);
  unlistenVisibility?.();
  unlistenBackendStatus?.();
  freezeDashboard();
});
</script>

<template>
  <div class="console-shell" :class="{ 'with-inspector': drawerOpen }" @click="handleDrawerOutside">
    <div class="console-content">
      <header class="console-header">
        <div class="console-heading">
          <h1>业务监控台</h1>
          <span class="console-link-state" :class="{ online: wsState === 'connected' }" role="status">{{ connectionLabels[wsState] }}</span>
        </div>
        <nav class="console-actions" aria-label="大屏操作">
          <details ref="toolsMenu" class="console-tool-menu">
            <summary class="console-button console-tool-toggle">监控工具</summary>
            <div class="console-tool-options" role="group" aria-label="监控工具">
              <button v-for="feature in dashboardFeatures" :key="feature.id" type="button" class="console-button"
                aria-haspopup="dialog" @click="openTool(() => openDashboardFeature(feature))">{{ feature.label }}</button>
              <button type="button" class="console-button" aria-haspopup="dialog"
                @click="openTool(() => reportVisible = true)">经营日报</button>
              <button type="button" class="console-button" aria-haspopup="dialog" aria-controls="incident-center-dialog"
                @click="openTool(() => setIncidentOpen(true))">异常中心</button>
            </div>
          </details>
          <button type="button" class="console-button" :disabled="refreshing" @click="handlePollAll">
            {{ refreshing ? "正在刷新…" : "立即刷新" }}
          </button>
          <button type="button" class="console-button" @click="handleToggleGlobalMute">
            {{ isGlobalMuted ? "取消静音" : "静音 1 小时" }}
          </button>
          <button type="button" class="console-button" title="Esc" @click="hideDashboard">隐藏</button>
          <button type="button" class="console-button console-primary" aria-haspopup="dialog"
            aria-controls="plugin-manager-dialog" @click="pluginManagerVisible = true">插件管理</button>
        </nav>
      </header>
      <p v-if="refreshError || backendStatus === 'failed' || backendStatus === 'reconnecting'" class="console-error" role="status">
        {{ refreshError || backendMessage || (backendStatus === 'failed' ? '采集引擎异常' : '采集引擎正在重连') }}
      </p>

      <ul class="console-kpis" aria-label="经营汇总">
        <li class="console-kpi kpi-revenue">
          <AgencyKpiBreakdown label="可提现人民币总计" :total="withdrawableTotal" :rows="withdrawableRows" :active="isVisible">
            <template #total>
              <strong :class="{ 'amount-changed': changedAmounts.has('cny_withdrawable_total') }">{{ withdrawableTotal }}</strong>
            </template>
          </AgencyKpiBreakdown>
          <small v-if="globalStats.coin_balance_total !== undefined">金币/平台币 <b :class="{ 'amount-changed': changedAmounts.has('coin_balance_total') }">{{ formatKpi(globalStats.coin_balance_total) }}</b></small>
        </li>
        <li class="console-kpi">
          <AgencyKpiBreakdown label="本月新增用户" :total="newUsersTotal" :rows="newUsersRows" :active="isVisible">
            <template #total><strong>{{ newUsersTotal }}</strong></template>
          </AgencyKpiBreakdown>
        </li>
        <li class="console-kpi">
          <button type="button" class="kpi-number" :disabled="(globalStats.server_online ?? globalStats.server_ok) >= globalStats.server_total" aria-label="查看未在线节点" @click="inspectIssues('nodes')"><strong>{{ globalStats.server_online ?? globalStats.server_ok }}<span class="kpi-denominator"> / {{ globalStats.server_total }}</span></strong></button><span>在线节点</span>
          <small v-if="websiteCoverage.total"><button type="button" class="kpi-number kpi-subnumber" :disabled="websiteCoverage.ok >= websiteCoverage.total" aria-label="查看站点探测异常" @click="inspectIssues('sites')">HTTPS 正常 {{ websiteCoverage.ok }} / {{ websiteCoverage.total }}</button></small>
        </li>
        <li class="console-kpi">
          <button type="button" class="kpi-number" :disabled="agencyCollectedOk >= agencyConfiguredTotal" aria-label="查看代理采集异常" @click="inspectIssues('collection')"><strong>{{ agencyCollectedOk }}<span class="kpi-denominator"> / {{ agencyConfiguredTotal }}</span></strong></button><span>代理采集成功</span>
        </li>
        <li class="console-kpi">
          <button type="button" class="kpi-number" :disabled="globalStats.agency_ok >= agencyConfiguredTotal" aria-label="查看代理业务异常" @click="inspectIssues('business')"><strong>{{ globalStats.agency_ok }}<span class="kpi-denominator"> / {{ agencyConfiguredTotal }}</span></strong></button><span>代理业务正常</span>
        </li>
        <li class="console-kpi kpi-alerts" :class="{ 'kpi-warning': globalStats.alert_count > 0 }">
          <button type="button" class="kpi-number" :disabled="!globalStats.alert_count" aria-label="查看异常模块" @click="inspectIssues('all')"><strong>{{ globalStats.alert_count }}</strong></button><span>异常模块</span>
          <small v-if="globalStats.pending_todo_count !== undefined">
            待办 {{ formatKpi(globalStats.pending_todo_count) }} · 到期 {{ formatKpi(globalStats.expiring_soon_total) }} ·
            回访 {{ formatKpi(globalStats.need_visit_total) }} · 失效 {{ formatKpi(globalStats.auth_expired_count) }}
          </small>
        </li>
      </ul>

      <dialog ref="issueDialog" class="console-modal issues-dialog" aria-labelledby="issue-heading" @click.self="issueDialog?.close()">
        <header><h2 id="issue-heading">{{ issueTitles[issueGroup] }}</h2><button class="console-button" @click="issueDialog?.close()">关闭</button></header>
        <button v-for="m in affected(issueGroup)" :key="m.module_id" type="button" class="issue-option" @click="issueDialog?.close(); inspectModule(m.module_id)">
          <strong>{{ m.name }}</strong><span>{{ issueReason(m) }}</span><span aria-hidden="true">›</span>
        </button>
        <p v-if="waitingForFirst">部分模块正在等待首次采集</p>
        <p v-else-if="!affected(issueGroup).length">当前没有异常模块</p>
      </dialog>

      <main class="console-main">
        <div class="console-workspace">
          <section class="dashboard-panel console-ledger" aria-labelledby="agency-ledger-heading">
            <div class="console-section-head">
              <h2 id="agency-ledger-heading">代理平台</h2><small v-if="agencyConfiguredTotal">{{ agencyConfiguredTotal }} 个平台</small>
            </div>
            <div class="ledger-tools">
              <div class="console-controls" role="group" aria-label="模块状态筛选">
                <button
                  v-for="filter in moduleFilters"
                  :key="filter.value"
                  type="button"
                  class="console-button console-compact"
                  :aria-pressed="moduleFilter === filter.value"
                  @click="moduleFilter = filter.value"
                >{{ filter.label }}</button>
              </div>
              <input v-model="searchQuery" class="console-search" type="search" aria-label="搜索模块" placeholder="搜索模块名 / ID" />
            </div>
            <AgencyLedger
              :feedback="collectionFeedback"
              v-if="agencyModules.length"
              :modules="agencyModules"
              :selected-module-id="selectedModuleId"
              :drawer-module-id="drawerOpen ? selectedModuleId : null"
              :active="isVisible"
              :choices="agencyTrendChoices"
              :read-history="recentAgencyHistory.read"
              @select="inspectTopology"
              @apply-overlays="handleApplyAgencyOverlays"
            />
            <p v-else class="console-empty" role="status">
              {{ searchQuery.trim() || moduleFilter !== 'all' ? '没有符合条件的代理平台' : '等待代理平台采集' }}
            </p>
          </section>
          <CollectionTopology
            :active-polls="activePolls"
            :feedback="collectionFeedback"
            :servers="serverModules"
            :websites="topologyWebsites"
            :server-order="serverOrder"
            :selected-module-id="selectedModuleId"
            :selected-metric-key="selectedMetricKey"
            :active="isVisible"
            @select="inspectTopology"
          >
            <template #extra>
              <FinancePlatformRows
                :active-polls="activePolls"
                v-if="financeConfigured"
                :configured-total="financeConfigured"
                :complete-total="financeModules.length - incompleteFinance.length"
                :feedback="collectionFeedback"
                @inspect-issues="inspectIssues('finance')"
                :modules="financeModules"
                :date="financeDate"
                :selected-module-id="selectedModuleId"
                :drawer-module-id="drawerOpen ? selectedModuleId : null"
                @select="inspectTopology"
              />
              <details v-if="websiteModules.length" open class="console-extra" aria-label="网站与自定义监控">
                <summary>网站与自定义监控 <small>{{ websiteModules.length }}</small></summary>
                <div class="console-other-list">
                  <button
                    v-for="mod in websiteModules"
                    :key="mod.module_id"
                    type="button"
                    class="console-other"
                    :aria-pressed="selectedModuleId === mod.module_id"
                    @click="inspectTopology(mod.module_id)"
                  >
                    <strong>{{ mod.name }}</strong><span>{{ mod.summary.badge_value }}</span><small>{{ statusLabels[mod.status] }}</small>
                  </button>
                </div>
              </details>
            </template>
          </CollectionTopology>
        </div>

        <div class="console-analysis">
          <section ref="plotPanel" class="dashboard-panel console-chart" aria-labelledby="dashboard-trend-heading">
            <header class="console-section-head chart-heading">
              <h2 id="dashboard-trend-heading" tabindex="-1">指标趋势</h2>
              <div v-if="selectedModule" class="console-selection" :class="{ 'selection-warning': canShowAlert }" aria-live="polite">
                <small>{{ selectedStatus !== 'ok' && selectedModule.summary.alert_dismissed ? '提示已关闭' : statusLabels[selectedStatus ?? ''] }}</small>
                <DismissAlertButton
                  v-if="canShowAlert && selectedModule.summary.alert_key"
                  :key="`${selectedModule.module_id}:${selectedModule.summary.alert_key}`"
                  :module-id="selectedModule.module_id"
                  :alert-key="selectedModule.summary.alert_key"
                  @dismissed="handleAlertDismissed"
                />
                <button type="button" class="console-button console-compact outline" @click="inspectModule(selectedModule.module_id)">查看详情</button>
              </div>
            </header>
            <div class="chart-meta">
              <div class="chart-name">
                <p class="chart-subject" :title="chartTitle">{{ chartTitle }}<small v-if="!showAgencyOverview && selectedMetric?.unit">{{ selectedMetric.unit }}</small></p>
                <p v-if="selectedInfo" class="chart-context" :title="selectedInfo">{{ selectedInfo }}</p>
                <p v-if="historyHours === 24 && !showAgencyOverview && selectedModule?.detail.features?.includes('demo-history')" class="chart-context">24 小时演示趋势</p>
              </div>
              <div class="chart-filters">
                <div class="console-controls" role="group" aria-label="历史周期">
                  <button
                    v-for="period in historyPeriods"
                    :key="period.hours"
                    type="button"
                    class="console-button console-compact"
                    :aria-pressed="historyHours === period.hours"
                    @click="handleSelectHistoryHours(period.hours)"
                  >{{ period.label }}</button>
                </div>
                <div v-if="showAgencyOverview ? agencyDailyAvailable : dailyPolicy" class="console-controls" role="group" aria-label="历史显示方式">
                  <button type="button" class="console-button console-compact" :aria-pressed="historyMode === 'raw'" @click="historyMode = 'raw'">原始值</button>
                  <button type="button" class="console-button console-compact" :aria-pressed="historyMode === 'daily'" @click="historyMode = 'daily'">日净增量</button>
                </div>
              </div>
            </div>
            <AgencyOverviewTrend
              v-if="showAgencyOverview"
              :incident-window="incidentWindow"
              @select-incident="inspectIncident"
              :series="agencyOverviewSeries"
              :loading="agencyOverviewLoading"
              :hours="historyHours"
              :poll-interval-sec="selectedModule?.poll_interval_sec"
              :daily="agencyDailyMode"
            />
            <TrendChart
              v-else
              :incident-window="incidentWindow"
              :metric-labels="selectedMetric ? { [selectedMetricKey]: selectedMetric.label } : undefined"
              :unit="selectedMetric?.unit"
              :poll-interval-sec="selectedModule?.poll_interval_sec"
              @select-incident="inspectIncident"
              :points="chartPoints"
              :sample-count="selectedPlot?.count"
              :metric-keys="[]"
              :selected-key="selectedMetricKey"
              :loading="selectedHistoryLoading"
              :daily="dailyMode"
              :overview="true"
              :hours="historyHours"
            />
            <button v-if="incidentWindowFailed" type="button" class="console-button console-compact" @click="refreshTimeline">异常时段读取失败 · 重试</button>
          </section>
          <IncidentCenter
            :incidents="centerIncidents"
            :module-names="moduleNames"
            :open="incidentOpen"
            :active="isVisible"
            :loading="incidentLoading"
            :failed="incidentFailed"
            :can-acknowledge="dismissibleModules.length > 0"
            :acknowledging="dismissingAll"
            :ack-error="dismissAllError"
            :can-clear-records="centerIncidents.length > 0"
            :clearing-records="clearingRecords"
            :clear-records-feedback="clearRecordsFeedback"
            :has-cleared-records="clearedThroughId > 0"
            @update:open="setIncidentOpen"
            @select="inspectIncident"
            @retry="loadIncidents"
            @acknowledge-all="handleDismissAll"
            @clear-records="handleClearRecords"
          >
            <template #alert-log>
              <div class="console-controls" role="group" aria-label="告警流水筛选">
                <button type="button" class="console-button console-compact" :aria-pressed="alertFilter === 'all'" @click="alertFilter = 'all'">全部</button>
                <button type="button" class="console-button console-compact" :aria-pressed="alertFilter === 'unread'" @click="alertFilter = 'unread'">未处理</button>
              </div>
              <p v-if="!filteredAlerts.length" class="console-empty">暂无告警记录</p>
              <div v-for="al in filteredAlerts.slice(0, 20)" :key="al.id ?? `${al.module_id}-${al.created_at}-${al.fingerprint}`" class="console-alert-row">
                <div class="alert-identity">
                  <time class="alert-time">{{ timeFormatter.format(al.created_at * 1000) }}</time>
                  <span :class="`text-${al.level}`">{{ statusLabels[al.level] }}</span>
                  <button v-if="modules[al.module_id]" type="button" class="console-button console-compact" @click="inspectModule(al.module_id)">
                    {{ modules[al.module_id].name }}
                  </button>
                  <span v-else>{{ al.module_id }}</span>
                </div>
                <span class="alert-message">{{ al.message }}</span>
                <button v-if="!al.acked_at && al.id" type="button" class="console-button console-compact" @click="handleAckAlert(al.id)">标为已处理</button>
                <small v-else-if="al.acked_at">已处理</small>
              </div>
            </template>
          </IncidentCenter>
        </div>
      </main>

      <footer class="console-footer">
        <div class="console-footer-state">
          <span>{{ latestUpdated ? `最近采集 ${timeFormatter.format(latestUpdated * 1000)}` : '等待首次采集' }}</span>
          <span v-if="restoredCount">已载入上次快照 {{ restoredCount }} 项</span>
        </div>
        <span v-if="serverInterval || websiteCoverage.total" class="console-footer-frequency">
          <template v-if="serverInterval">服务器 {{ serverInterval }} 秒一轮</template>
          <template v-if="serverInterval && websiteCoverage.total"> · </template>
          <template v-if="websiteCoverage.total">网站由本机独立拨测</template>
        </span>
        <span class="console-footer-shortcut"><kbd>Esc</kbd> {{ drawerOpen ? '关闭详情' : '隐藏大屏' }}</span>
      </footer>
    </div>

    <Transition name="console-inspector">
      <div v-if="drawerOpen && selectedModule" ref="drawerDock" class="inspector-dock">
        <ModuleDrawer
          :module="selectedModule"
          :active-attempt="activeAttempts[selectedModule.module_id]"
          :changed-amounts="collectionFeedback[selectedModule.module_id]?.amounts"
          :finance-date="financeDate"
          :recent-incidents="drawerIncidents"
          :busy-action-id="busyActions[selectedModule.module_id]"
          :action-message="drawerMessages[selectedModule.module_id]"
          :diagnostic-incident="diagnosticIncident"
          :incident-window="incidentWindow"
          :incident-window-failed="incidentWindowFailed"
          @reload-incidents="refreshTimeline"
          @select-incident="inspectIncident"
          :history-points="drawerPoints"
          :sample-count="drawerPlot?.count"
          @plot-limit="drawerLimit = $event"
          v-model:history-mode="historyMode"
          :selected-metric-key="selectedMetricKey"
          :loading-history="historyHours > 24 ? !!drawerPlot?.loading : selectedHistoryLoading"
          :history-hours="historyHours"
          @close="closeDrawer"
          @trigger-action="handleTriggerAction"
          @alert-dismissed="handleAlertDismissed"
          @focus-trend="focusDrawerTrend"
          @expand-metrics="openExpandedMetrics"
          @open-feature="openModuleFeature"
          @select-metric-key="handleSelectMetricKey"
          @select-history-hours="handleSelectHistoryHours"
        />
      </div>
    </Transition>

    <dialog ref="metricsDialog" class="console-modal drawer-metrics-dialog" aria-labelledby="drawer-metrics-heading" @click.self="metricsDialog?.close()" @close="metricsExpanded = false">
      <section v-if="metricsExpanded && selectedModule">
        <header>
          <h2 id="drawer-metrics-heading">{{ safeDrawerText(selectedModule.name) }} · 完整指标</h2>
          <button type="button" class="console-button" autofocus @click="metricsDialog?.close()">关闭</button>
        </header>
        <table class="metrics-table">
          <thead><tr><th scope="col">指标</th><th scope="col">当前值</th><th scope="col">状态</th></tr></thead>
          <tbody><tr v-for="metric in expandedMetrics" :key="metric.key">
            <th scope="row">{{ metric.label }}</th><td>{{ formatDrawerMetric(metric) }}</td><td>{{ statusLabels[metric.status] }}</td>
          </tr></tbody>
        </table>
      </section>
    </dialog>

    <component v-if="activeFeatureModule && activeFeature?.definition.module"
      :key="`${activeFeature.definition.id}:${activeFeatureModule.module_id}:${activeFeature.view}`"
      :is="activeFeature.definition.module.panel" :module-id="activeFeatureModule.module_id"
      :module-name="safeDrawerText(activeFeatureModule.name)" :view="activeFeature.view" @close="closeFeature" />
    <component v-else-if="activeFeature && !activeFeature.moduleId" :key="activeFeature.definition.id"
      :is="activeFeature.definition.overview" :visible="true" :inspectable-modules="featureModuleIds"
      @close="closeFeature" @open-module="openFeatureModule" />
    <PluginManager :visible="pluginManagerVisible" @close="pluginManagerVisible = false" />
    <DailyReportDialog :visible="reportVisible" @close="reportVisible = false" />
    <ActionDialog
      :visible="dialogVisible"
      :module-name="safeDrawerText(dialogModule?.name)"
      :action="dialogAction"
      :submitting="dialogSubmitting"
      :error="dialogError"
      @cancel="closeActionDialog"
      @confirm="handleDialogConfirm"
    />
  </div>
</template>

<style scoped>
.console-shell {
  --console-gap: 10px;
  --panel-padding: 12px;
  --dashboard-plot-height: clamp(145px, 19vh, 218px);
  --dashboard-plot-min-height: var(--dashboard-plot-height);
  --console-inline-pad: clamp(10px, 1vw, 24px);
  --inspector-width: min(clamp(460px, 31vw, 520px), calc(100vw - 148px));
  display: flex;
  flex-direction: column;
  height: 100vh;
  height: 100dvh;
  overflow: auto;
  scrollbar-width: thin;
  scrollbar-color: var(--console-scroll) var(--console-canvas);
  color: var(--console-ink);
  background: var(--console-canvas);
  font-variant-numeric: tabular-nums;
}
.console-content {
  container: console-layout / inline-size;
  display: flex;
  flex-shrink: 0;
  flex-direction: column;
  width: 100%;
  max-width: 1960px;
  margin-inline: auto;
  padding: 7px var(--console-inline-pad) 0;
}
.with-inspector .console-content {
  max-width: calc(1960px + var(--inspector-width));
  padding-inline-end: calc(var(--inspector-width) + var(--console-inline-pad));
}
.console-shell :is(h1, h2, h3, p) { margin: 0; }
.console-shell h2 { font-size: 15px; font-weight: 650; letter-spacing: .02em; }
.console-header, .console-heading, .console-actions, .console-controls { display: flex; flex-wrap: wrap; align-items: center; }
.console-header { justify-content: space-between; min-height: 37px; gap: 3px 14px; padding-bottom: 4px; }
.console-heading { gap: 4px 10px; }
.console-heading h1 { font-size: 21px; font-weight: 680; letter-spacing: .025em; }
.console-link-state { color: var(--console-muted); font-size: 11px; white-space: nowrap; }
.console-link-state::before { content: ""; display: inline-block; width: 5px; height: 5px; margin: 0 6px 2px 0; border-radius: 50%; background: currentColor; }
.console-link-state.online { color: var(--console-cyan); }
.console-actions { gap: 4px 7px; }
.console-controls { gap: 2px; }
.console-button { border: 1px solid transparent; padding: 6px 8px; border-radius: 5px; background: transparent; color: var(--console-muted); font: inherit; font-size: 12px; cursor: pointer; white-space: nowrap; transition: background-color .15s ease, color .15s ease; }
.console-button:is([aria-pressed="true"], :hover:not(:disabled)) { background: #75daff19; color: #dbf5ff; }
.console-button:disabled { cursor: default; opacity: .7; }
.console-button:focus-visible, .console-search:focus-visible { outline: 2px solid var(--console-cyan); outline-offset: 1px; }
.console-button.outline { color: #e3f7ff; }
.console-button.console-primary { color: #061b26; background: #65d6f0; border-color: #9ce9f8; font-weight: 700; padding-inline: 11px; }
.console-button.console-primary:hover { color: #061b26; background: #a6ecfa; }
.console-tool-menu { position: relative; }
.console-tool-toggle { display: flex; align-items: center; gap: 6px; color: #e3f7ff; border-color: #415e70; list-style: none; }
.console-tool-toggle::-webkit-details-marker { display: none; }
.console-tool-toggle::after { content: ""; width: 5px; height: 5px; border-right: 1px solid currentColor; border-bottom: 1px solid currentColor; transform: translateY(-1px) rotate(45deg); }
.console-tool-menu[open] > .console-tool-toggle { background: #75daff19; }
.console-tool-options { position: absolute; inset-inline-start: 0; top: calc(100% + 5px); z-index: 8; display: grid; min-width: 123px; padding: 4px; background: var(--console-modal); border: 1px solid #415e70; border-radius: 6px; box-shadow: 0 8px 20px #0006; }
.console-tool-options > button { text-align: left; color: #e3f7ff; }
.console-button.outline { border-color: #415e70; }
.console-button.console-compact { padding: 4px 6px; font-size: 11px; }
.console-error { max-height: 42px; overflow: auto; padding: 5px 0; color: var(--console-amber); font-size: 12px; }
.console-kpis { display: grid; grid-template-columns: minmax(0, 1.25fr) repeat(4, minmax(0, 1fr)) minmax(0, 1.65fr); margin: 0 0 var(--console-gap); padding: 0; list-style: none; border-block: 1px solid var(--console-card-border); background: var(--console-card); }
.console-kpi { display: grid; min-width: 0; align-content: start; justify-items: start; gap: 2px; padding: 7px 11px; }
.console-kpi + .console-kpi { border-left: 1px solid var(--console-card-border); }
.console-kpi > span, .console-kpi :deep(.agency-kpi-breakdown-label) { order: -1; }
.console-kpi :deep(.agency-kpi-breakdown-trigger) { justify-items: start; }
.kpi-number { background: none; color: inherit; border: 0; padding: 0; line-height: 1; }
.kpi-number:enabled, .issue-option { cursor: pointer; }
.kpi-subnumber { font: inherit; }
.console-shell :deep(.amount-changed) { animation: amount-change .9s ease-out; }
@keyframes amount-change { from { background-color: #256477; } to { background-color: transparent; } }
@media (prefers-reduced-motion: reduce) { .console-shell :deep(.amount-changed) { animation: none; text-decoration: underline; } }
.kpi-number:enabled:hover { text-decoration: underline; text-underline-offset: 4px; }
.issues-dialog { border-radius: 8px; width: min(440px, 90vw); max-height: 70vh; }
.issues-dialog header, .issue-option { display: flex; gap: 12px; align-items: center; justify-content: space-between; }
.issues-dialog h2 { font-size: 18px; }
.issue-option { width: 100%; border: 0; border-top: 1px solid #354b5c; text-align: left; padding: 12px 3px; background: transparent; color: inherit; }
.issue-option span { color: var(--console-muted); }
.console-kpi strong { font-family: "Segoe UI", system-ui, sans-serif; font-size: 25px; font-weight: 600; line-height: 1; letter-spacing: -.025em; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.console-kpi > span { color: var(--console-muted); font-size: 12px; }
.console-kpi small { color: var(--console-muted); font-size: 11px; }
.kpi-denominator { color: var(--console-muted); font-size: .76em; font-weight: 500; white-space: nowrap; }
.kpi-revenue { --kpi-breakdown-total: var(--console-revenue); }
.kpi-revenue strong { color: var(--console-revenue); }
.kpi-alerts strong { color: var(--console-quiet-ok); }
.kpi-alerts.kpi-warning { background: var(--console-danger-bg); box-shadow: inset 0 -1px var(--console-danger); }
.kpi-alerts.kpi-warning strong { color: var(--console-danger); }
.console-main { display: grid; gap: var(--console-gap); min-width: 0; }
.console-workspace, .console-analysis {
  display: grid;
  min-width: 0;
  border-block: 1px solid var(--console-card-border);
  background: var(--console-card);
}
.console-workspace { grid-template-columns: clamp(300px, 28cqi, 420px) minmax(0, 1fr); }
.console-analysis { grid-template-columns: minmax(0, 1.65fr) minmax(0, 1fr); }
.console-main :deep(.dashboard-panel) {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  padding: var(--panel-padding);
}
.console-workspace > :nth-child(2), .console-analysis > :nth-child(2) { border-inline-start: 1px solid var(--console-card-border); }
.console-section-head { display: flex; align-items: baseline; justify-content: space-between; gap: 6px 14px; flex-wrap: wrap; }
.console-section-head small { color: var(--console-muted); font-size: 12px; }
.ledger-tools { display: flex; align-items: center; flex-wrap: wrap; gap: 3px 6px; margin-block: 5px 3px; }
.console-search { flex: 1 1 96px; min-width: 0; width: 100%; padding: 3px 6px; border: 1px solid var(--console-line); border-radius: 3px; background: var(--console-canvas); color: var(--console-ink); font: inherit; font-size: 12px; }
.console-search::placeholder { color: #9ab5c9; }
.console-empty { padding: 10px 0; color: var(--console-muted); font-size: 12px; }
.console-chart :deep(.overview-trend), .console-chart :deep(.agency-overview) { flex: none; }
.console-chart :deep(.overview-trend > .trend-plot-frame), .console-chart :deep(.agency-overview-frame) {
  grid-template-rows: var(--dashboard-plot-height) auto;
}
.chart-heading { align-items: center; min-height: 25px; }
.chart-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 3px 9px; margin-block: 4px 3px; }
.chart-name { flex: 1 1 160px; min-width: 0; }
.chart-name p { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-subject { font-size: 13px; color: #dbedf9; font-weight: 540; }
.chart-subject small { margin-inline-start: 7px; color: var(--console-muted); font-size: 11px; }
.chart-context { color: var(--console-muted); font-size: 11px; }
.chart-filters, .console-selection { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 9px; }
.chart-filters .console-controls { flex-wrap: nowrap; }
.console-selection { justify-content: end; min-width: 0; }
.console-selection small { color: #afd9ec; font-size: 11px; }
.console-selection.selection-warning small { color: var(--console-amber); }
.console-selection :deep(.btn-xs) { background: transparent; border-color: #456779; border-radius: 5px; color: #e3f7ff; }
.console-selection :deep(.alert-dismiss-error) { font-size: 11px; }
.console-extra { flex: none; border-top: 1px solid var(--console-line); padding-top: 5px; }
.console-extra summary { width: fit-content; padding: 2px; color: var(--console-muted); font-size: 12px; cursor: pointer; }
.console-extra small { margin-left: 4px; color: var(--console-muted); }
.console-other-list { max-height: 105px; overflow: auto; scrollbar-width: thin; scrollbar-color: var(--console-scroll) transparent; }
.console-other { display: grid; grid-template-columns: 2fr 1fr auto; align-items: center; gap: 8px; width: 100%; border: 0; border-bottom: 1px solid #29445692; padding: 8px 2px; background: transparent; color: var(--console-ink); font: inherit; font-size: 13px; text-align: left; cursor: pointer; }
.console-other:is(:hover, [aria-pressed="true"]) { background: #75daff15; }
.console-other strong, .console-other > span { overflow-wrap: anywhere; }
.console-alert-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 3px 8px; align-items: baseline; border-bottom: 1px solid #29445692; padding: 5px 0; font-size: 12px; }
.alert-identity { grid-column: 1 / -1; display: flex; flex-wrap: wrap; align-items: baseline; gap: 3px 8px; }
.alert-message { min-width: 0; overflow-wrap: anywhere; }
.alert-time, .console-alert-row small { color: var(--console-muted); }
.console-footer { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; min-height: 27px; gap: 3px 12px; padding-block: 4px; color: var(--console-muted); font-size: 11px; }
.console-footer-state { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; }
.console-footer-state > span + span { border-left: 1px solid #345266; padding-left: 12px; }
.console-footer-shortcut { margin-left: auto; }
.console-footer kbd { padding: 1px 4px; border: 1px solid #39576b; border-radius: 3px; color: #d3e8f6; font: inherit; }
.inspector-dock { position: fixed; z-index: 40; inset: 0 0 0 auto; width: var(--inspector-width); box-shadow: var(--console-drawer-shadow); }
.console-inspector-enter-active, .console-inspector-leave-active { transition: transform .18s ease; }
.console-inspector-leave-active { pointer-events: none; }
.console-inspector-enter-from, .console-inspector-leave-to { transform: translateX(100%); }
.drawer-metrics-dialog { width: min(840px, 94vw); max-height: 80vh; overflow: auto; border-radius: 10px; }
.drawer-metrics-dialog header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.drawer-metrics-dialog :is(td, th) { overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }

@container console-layout (max-width: 970px) {
  .console-kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .console-kpi:nth-child(4) { border-left: 0; }
  .console-kpi:nth-child(n+4) { border-top: 1px solid var(--console-card-border); }
}
@container console-layout (max-width: 780px) {
  .console-workspace, .console-analysis { grid-template-columns: minmax(0, 1fr); }
  .console-workspace > :nth-child(2), .console-analysis > :nth-child(2) { border-inline-start: 0; border-top: 1px solid var(--console-card-border); }
  .console-footer-frequency { order: 1; }
}
@container console-layout (max-width: 450px) {
  .console-kpi { padding-inline: 6px; }
  .console-kpi strong { font-size: 21px; }
  .console-actions { gap: 0 2px; }
  .console-actions .console-button { padding-inline: 5px; }
  .chart-name p { overflow-wrap: anywhere; white-space: normal; }
}
@container console-layout (max-width: 310px) {
  .console-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .console-kpi:nth-child(odd) { border-left: 0; }
  .console-kpi:nth-child(even) { border-left: 1px solid var(--console-card-border); }
  .console-kpi:nth-child(n+3) { border-top: 1px solid var(--console-card-border); }
  .console-kpi strong { font-size: 18px; }
  .console-ledger :deep(.agency-labels), .console-ledger :deep(.agency-row) { grid-template-columns: minmax(0, 1fr) auto; }
  .console-ledger :deep(.agency-labels > :nth-child(2)), .console-ledger :deep(.agency-trace) { display: none; }
  .console-ledger :deep(.agency-row strong) { white-space: normal; overflow-wrap: anywhere; }
}
@media (max-width: 720px) {
  .with-inspector { --console-inline-pad: 7px; --panel-padding: 7px; }
}
@media (prefers-reduced-motion: reduce) {
  .console-button { transition: none; }
  .console-inspector-enter-active, .console-inspector-leave-active { transition: none; }
}
</style>
