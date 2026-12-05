<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { usePlotPrecision } from "../services/plotHistory";
import type { HistoryPoint, Incident, IncidentWindow, ModuleAction, ModuleSnapshot } from "../types/contract";
import { dashboardFeatures } from "../features/dashboardFeatures";
import { getDailyCounterPolicy, historyPeriods, type HistoryHours, type HistoryMode } from "../services/metricHistory";
import { financeFields, isLastValidFinanceMetric, isPlatformFinanceModule } from "../services/platformFinance";
import { categoryLabels, statusLabels } from "../services/statusLabels";
import {
  drawerActions, drawerBackendUrl, drawerCollectionFacts, drawerKpis, drawerMetrics, drawerMetricTone, formatDrawerMetric,
  isDrawerMetricVisible, safeDrawerText,
} from "../services/moduleDrawer";
import CollectionDiagnostics from "./CollectionDiagnostics.vue";
import DismissAlertButton from "./DismissAlertButton.vue";
import TrendChart from "./TrendChart.vue";

const props = defineProps<{
  module: ModuleSnapshot | null;
  financeDate: string;
  activeAttempt?: number;
  changedAmounts?: string[];
  historyPoints: HistoryPoint[];
  sampleCount?: number;
  selectedMetricKey: string;
  loadingHistory: boolean;
  historyHours: HistoryHours;
  diagnosticIncident?: Incident | null;
  incidentWindow?: IncidentWindow | null;
  incidentWindowFailed?: boolean;
  recentIncidents?: Incident[];
  busyActionId?: string;
  actionMessage?: { text: string; error: boolean };
}>();

const emit = defineEmits<{
  (e: "plot-limit", limit: number): void;
  (e: "close"): void;
  (e: "select-incident", incident: Incident): void;
  (e: "reload-incidents"): void;
  (e: "trigger-action", module: ModuleSnapshot, action: ModuleAction): void;
  (e: "alert-dismissed", moduleId: string, alertKey: string): void;
  (e: "select-metric-key", key: string): void;
  (e: "select-history-hours", hours: HistoryHours): void;
  (e: "focus-trend"): void;
  (e: "expand-metrics"): void;
  (e: "open-feature", moduleId: string, featureId: string, view: string): void;
}>();

const panel = ref<HTMLElement | null>(null);
const moreActions = ref<HTMLDetailsElement | null>(null);
const financeModule = computed(() => !!props.module && isPlatformFinanceModule(props.module));
const visibleMetrics = computed(() => props.module ? drawerMetrics(props.module, props.financeDate) : []);
const kpis = computed(() => props.module ? drawerKpis(props.module, visibleMetrics.value) : []);
const details = computed(() => {
  const featured = new Set(kpis.value.map(({ key }) => key));
  return visibleMetrics.value.filter(({ key }) => !featured.has(key));
});
const snapshotMetricLabels = computed(() => new Map(props.module?.detail.metrics.map(({ key, label }) => [key, label])));
const visibleMetricLabels = computed(() => new Map(visibleMetrics.value.map(({ key, label }) => [key, label])));
const fallbackTrendLabels = new Map([
  ["cpu", "CPU 使用率"], ["memory", "内存使用率"], ["disk", "磁盘使用率"], ["response_ms", "响应时间"],
]);
const trendKeys = computed(() => {
  const module = props.module;
  if (!module) return [];
  const declared = module.detail.chart_series_keys;
  const keys = declared?.length ? declared : financeModule.value
    ? financeFields.map(({ key }) => key)
    : visibleMetrics.value.filter(({ numeric_value }) => numeric_value != null).map(({ key }) => key);
  const selected = visibleMetricLabels.value.has(props.selectedMetricKey) ? [props.selectedMetricKey] : [];
  return [...new Set([...keys, ...selected])].filter((key) => isDrawerMetricVisible(module, key, snapshotMetricLabels.value.get(key)));
});
const trendLabels = computed(() => Object.fromEntries(trendKeys.value.map((key) => [
  key, visibleMetricLabels.value.get(key) || fallbackTrendLabels.get(key) || safeDrawerText(key),
])));
const lastAttempt = computed(() => props.activeAttempt ?? props.module?.detail.collection?.last_attempt_at ?? props.module?.updated_at ?? 0);
const collectionFacts = computed(() => props.module
  ? drawerCollectionFacts(props.module, visibleMetrics.value, props.activeAttempt) : null);
const safeModule = computed(() => {
  const module = props.module;
  if (!module) return null;
  const collection = module.detail.collection;
  return {
    ...module,
    summary: { ...module.summary, alert_msg: safeDrawerText(module.summary.alert_msg) || null },
    detail: {
      ...module.detail,
      collection: collection ? {
        ...collection, reason: safeDrawerText(collection.reason) || null,
        persistence_error: safeDrawerText(collection.persistence_error) || null,
      } : collection,
      raw_error: safeDrawerText(module.detail.raw_error) || null,
    },
  };
});
const incidentMessage = (incident: Incident) => safeDrawerText(incident.message) || "暂无事件摘要";
const safeIncident = computed(() => props.diagnosticIncident
  ? { ...props.diagnosticIncident, message: incidentMessage(props.diagnosticIncident) } : null);
const safeIncidentWindow = computed(() => props.incidentWindow && {
  ...props.incidentWindow,
  intervals: props.incidentWindow.intervals.map((interval) => ({
    ...interval, incident: { ...interval.incident, message: incidentMessage(interval.incident) },
  })),
});
const relatedEvents = computed(() => (props.recentIncidents ?? [])
  .filter((incident) => incident.module_id === props.module?.module_id)
  .slice(0, 5)
);
const showBanner = computed(() => {
  const status = props.module?.status;
  return status === "auth_expired" || status === "error" || status === "warn";
});
const bannerMessage = computed(() => {
  if (props.module?.status === "auth_expired") return "登录态已失效，调度器已自动挂起轮询（防风控），请先重新登录或更新凭据后恢复。";
  if (props.module?.summary.alert_dismissed) return "当前提示已关闭";
  return safeModule.value?.summary.alert_msg || safeModule.value?.detail.collection?.reason || "";
});

const actionSet = computed(() => props.module ? drawerActions(props.module) : { primary: undefined, secondary: [] });
const moduleFeatures = computed(() => {
  const snapshot = props.module;
  return snapshot ? dashboardFeatures.flatMap(({ id, module }) =>
    module?.supports(snapshot) ? [{ id, entry: module.entry }] : []) : [];
});
type Shortcut =
  | { key: string; kind: "module"; label: string; action: ModuleAction }
  | { key: string; kind: "link"; label: string; href: string }
  | { key: string; kind: "details" | "trend"; label: string };

const shortcuts = computed<Shortcut[]>(() => {
  const result: Shortcut[] = actionSet.value.secondary
    .filter(({ id }) => !dashboardFeatures.some(({ module }) => module?.ownsAction?.(id)))
    .map((action) => ({ key: action.id, kind: "module", label: safeDrawerText(action.label), action }));
  const backendUrl = props.module && drawerBackendUrl(props.module);
  if (backendUrl) result.splice(1, 0, { key: "drawer-backend", kind: "link", label: "打开后台", href: backendUrl });
  if (visibleMetrics.value.length > 4) result.splice(2, 0, { key: "drawer-details", kind: "details", label: "展开台账" });
  if (trendKeys.value.length) result.splice(3, 0, { key: "drawer-trend", kind: "trend", label: "聚焦趋势" });
  return result;
});
const inlineCount = computed(() => {
  const available = actionSet.value.primary ? 3 : 4;
  return shortcuts.value.length > available ? available - 1 : available;
});
const inlineShortcuts = computed(() => shortcuts.value.slice(0, inlineCount.value));
const overflowShortcuts = computed(() => shortcuts.value.slice(inlineCount.value));
const isCollecting = computed(() => props.activeAttempt !== undefined || !!props.module?.detail.collection?.in_progress);

function actionDisabled(action: ModuleAction): boolean {
  return Boolean(props.busyActionId) || (action.id === "force_poll" &&
    (isCollecting.value || props.module?.detail.collection?.paused === true || props.module?.status === "auth_expired"));
}

function actionLabel(action: ModuleAction) {
  if (action.id === "force_poll" && (props.busyActionId === action.id || isCollecting.value)) return "采集中…";
  if (props.busyActionId === action.id) return "执行中…";
  return safeDrawerText(action.label);
}

function trigger(action: ModuleAction) {
  if (props.module && !actionDisabled(action)) emit("trigger-action", props.module, action);
}

function runShortcut(shortcut: Shortcut) {
  if (moreActions.value?.open) {
    moreActions.value.open = false;
    moreActions.value.querySelector("summary")?.focus({ preventScroll: true });
  }
  if (shortcut.kind === "module") trigger(shortcut.action);
  else if (shortcut.kind === "details") emit("expand-metrics");
  else if (shortcut.kind === "trend") emit("focus-trend");
}

const timeFormatter = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
function formatTime(timestamp: number) {
  return timestamp > 0 && Number.isFinite(new Date(timestamp * 1000).getTime())
    ? timeFormatter.format(timestamp * 1000) : "—";
}

const historyPreference = defineModel<HistoryMode>("historyMode", { default: "raw" });
const plotPanel = ref<HTMLElement | null>(null);
const plotLimit = usePlotPrecision(plotPanel);
const dailyPolicy = computed(() => getDailyCounterPolicy(props.module, props.selectedMetricKey));
const dailyMode = computed(() => Boolean(dailyPolicy.value && historyPreference.value === "daily"));
watch(plotLimit, (limit) => emit("plot-limit", limit));
watch(() => props.module?.module_id, () => {
  if (panel.value) panel.value.scrollTop = 0;
  if (moreActions.value) moreActions.value.open = false;
});
</script>

<template>
  <aside v-if="module" id="module-drawer" ref="panel" class="drawer-panel" aria-labelledby="module-drawer-title">
    <header class="drawer-header">
      <div class="drawer-header-copy">
        <p class="drawer-category">{{ financeModule ? '自营平台' : categoryLabels[module.category] }} · {{ safeDrawerText(module.module_id) }}</p>
        <h3 id="module-drawer-title" class="drawer-title">{{ safeDrawerText(module.name) }}</h3>
        <div class="drawer-header-status">
          <span class="status-pill" :class="`pill-${module.status}`">{{ statusLabels[module.status] }}</span>
          <span>最近采集 <time>{{ formatTime(lastAttempt) }}</time></span>
        </div>
      </div>
      <button type="button" class="btn btn-ghost drawer-close" aria-label="关闭模块详情" @click="emit('close')">关闭</button>
    </header>

    <div class="drawer-content">
      <div v-if="showBanner" class="drawer-banner" :class="`drawer-banner-${module.status}`">
        {{ bannerMessage || statusLabels[module.status] }}
      </div>

      <dl v-if="kpis.length" class="drawer-kpis" aria-label="核心指标">
        <div v-for="item in kpis" :key="item.key" class="drawer-kpi" :data-tone="item.status" :data-value-tone="item.monetary ? 'money' : undefined">
          <dt>{{ item.label }}</dt>
          <dd>
            <strong :class="{ 'amount-changed': changedAmounts?.includes(item.key) }">{{ item.value }}</strong>
            <small v-if="financeModule && visibleMetrics.some((metric) => metric.key === item.key && isLastValidFinanceMetric(metric))">上次有效</small>
          </dd>
        </div>
      </dl>

      <section v-if="actionSet.primary || shortcuts.length" class="drawer-operation">
        <div class="drawer-actions" role="group" aria-label="模块快捷操作">
          <button v-if="actionSet.primary" type="button" class="btn btn-primary drawer-action-primary"
            :disabled="actionDisabled(actionSet.primary)" @click="trigger(actionSet.primary)">
            {{ actionLabel(actionSet.primary) }}
          </button>
          <template v-for="shortcut in inlineShortcuts" :key="shortcut.key">
            <a v-if="shortcut.kind === 'link'" class="btn btn-secondary drawer-link" :href="shortcut.href" target="_blank" rel="noopener noreferrer">{{ shortcut.label }}</a>
            <button v-else type="button" class="btn btn-secondary"
              :disabled="shortcut.kind === 'module' && actionDisabled(shortcut.action)" @click="runShortcut(shortcut)">
              {{ shortcut.kind === 'module' ? actionLabel(shortcut.action) : shortcut.label }}
            </button>
          </template>
          <details v-if="overflowShortcuts.length" ref="moreActions" class="drawer-more">
            <summary class="btn btn-secondary">更多</summary>
            <div class="drawer-menu">
              <template v-for="shortcut in overflowShortcuts" :key="shortcut.key">
                <a v-if="shortcut.kind === 'link'" :href="shortcut.href" target="_blank" rel="noopener noreferrer" @click="runShortcut(shortcut)">{{ shortcut.label }}</a>
                <button v-else type="button" :disabled="shortcut.kind === 'module' && actionDisabled(shortcut.action)" @click="runShortcut(shortcut)">
                  {{ shortcut.kind === 'module' ? actionLabel(shortcut.action) : shortcut.label }}
                </button>
              </template>
            </div>
          </details>
        </div>
        <p v-if="actionMessage" class="drawer-action-feedback" :class="{ 'is-error': actionMessage.error }" role="status">
          {{ safeDrawerText(actionMessage.text) }}
        </p>
      </section>

      <component v-for="feature in moduleFeatures" :key="`${module.module_id}:${feature.id}`" :is="feature.entry"
        :module="module" class="drawer-section" @open="emit('open-feature', module.module_id, feature.id, $event)" />

      <section v-if="details.length" class="drawer-section">
        <h4>{{ module.category === 'agency' || financeModule ? '业务明细' : '指标明细' }}</h4>
        <dl class="drawer-metrics">
          <div v-for="metric in details" :key="metric.key" class="drawer-metric">
            <dt>{{ metric.label }}</dt>
            <dd>
              <span :data-value-tone="drawerMetricTone(metric)" :class="{ 'amount-changed': changedAmounts?.includes(metric.key) }">{{ formatDrawerMetric(metric) }}</span>
              <small v-if="metric.status !== 'ok'" class="status-pill" :class="`pill-${metric.status}`">
                {{ financeModule && isLastValidFinanceMetric(metric) ? '上次有效' : statusLabels[metric.status] }}
              </small>
            </dd>
          </div>
        </dl>
      </section>

      <div v-if="safeModule && collectionFacts" class="drawer-section drawer-diagnostic" :key="module.module_id">
        <CollectionDiagnostics :module="safeModule" :incident="safeIncident" :active-attempt="activeAttempt" />
        <dl class="drawer-metrics drawer-diagnostic-facts">
          <div class="drawer-metric"><dt>采集方式</dt><dd>{{ collectionFacts.method }}</dd></div>
          <div class="drawer-metric"><dt>轮询状态</dt><dd>{{ collectionFacts.polling }}</dd></div>
          <div v-if="collectionFacts.consecutiveFailures !== undefined" class="drawer-metric">
            <dt>连续失败</dt><dd>{{ collectionFacts.consecutiveFailures }} 次</dd>
          </div>
        </dl>
        <details v-if="safeModule.detail.raw_error && safeModule.detail.raw_error !== safeModule.detail.collection?.reason" class="drawer-error">
          <summary>查看错误摘要</summary>
          <pre class="raw-error-box">{{ safeModule.detail.raw_error }}</pre>
        </details>
      </div>

      <section class="drawer-section">
        <div class="drawer-section-heading">
          <h4>关联异常动态</h4>
          <DismissAlertButton v-if="module.summary.alert_key && !module.summary.alert_dismissed"
            :key="`${module.module_id}:${module.summary.alert_key}`" :module-id="module.module_id" :alert-key="module.summary.alert_key"
            @dismissed="(id, key) => emit('alert-dismissed', id, key)" />
        </div>
        <p v-if="!relatedEvents.length" class="drawer-empty">暂无关联记录</p>
        <ul v-else class="drawer-events">
          <li v-for="incident in relatedEvents" :key="incident.id" class="drawer-event"
            :data-incident-status="incident.resolved_at == null ? 'active' : 'resolved'" :data-level="incident.level">
            <div class="drawer-event-meta">
              <span>{{ incident.resolved_at != null ? '已恢复' : incident.level === 'error' ? '故障 · 进行中' : '预警 · 进行中' }}</span>
              <span v-if="incident.dismissed_at != null" class="drawer-event-dismissed">提示已关闭</span>
              <time>{{ formatTime(incident.resolved_at ?? incident.last_seen_at) }}</time>
            </div>
            <p>{{ incidentMessage(incident) }}</p>
          </li>
        </ul>
      </section>

      <section v-if="trendKeys.length" ref="plotPanel" class="drawer-section">
        <h4>历史趋势</h4>
        <div class="history-controls">
          <div class="trend-keys" role="group" aria-label="历史周期">
            <button v-for="period in historyPeriods" :key="period.hours" type="button" class="btn-xs"
              :class="{ 'btn-key-active': historyHours === period.hours }" :aria-pressed="historyHours === period.hours"
              @click="emit('select-history-hours', period.hours)">{{ period.label }}</button>
          </div>
          <div v-if="dailyPolicy" class="trend-keys" role="group" aria-label="历史显示方式">
            <button type="button" class="btn-xs" :class="{ 'btn-key-active': !dailyMode }" :aria-pressed="!dailyMode" @click="historyPreference = 'raw'">原始值</button>
            <button type="button" class="btn-xs" :class="{ 'btn-key-active': dailyMode }" :aria-pressed="dailyMode" @click="historyPreference = 'daily'">日净增量</button>
          </div>
        </div>
        <p v-if="dailyMode" class="trend-note">按本地日期计算，缺少比较样本或计数重置的日期留空。</p>
        <TrendChart
          :incident-window="safeIncidentWindow" :hours="historyHours" :points="historyPoints" :sample-count="sampleCount"
          :daily="dailyMode" :metric-keys="trendKeys" :metric-labels="trendLabels"
          :unit="visibleMetrics.find((metric) => metric.key === selectedMetricKey)?.unit"
          :poll-interval-sec="module.poll_interval_sec" :selected-key="selectedMetricKey" :loading="loadingHistory"
          @select-incident="emit('select-incident', $event)" @select-key="(key) => emit('select-metric-key', key)"
        />
        <button v-if="incidentWindowFailed" type="button" class="btn-xs" @click="emit('reload-incidents')">异常时段读取失败 · 重试</button>
      </section>
    </div>
  </aside>
</template>

<style scoped>
.drawer-panel {
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
  display: block;
  padding: 0;
  overflow: auto;
  overscroll-behavior: contain;
  scroll-padding-top: 96px;
  scrollbar-width: thin;
  scrollbar-color: var(--console-scroll) var(--console-drawer);
  color: var(--console-ink);
  background: var(--console-drawer);
  border-inline-start: 1px solid var(--console-drawer-border);
}
.drawer-header {
  position: sticky;
  z-index: 2;
  top: 0;
  display: flex;
  padding: 13px clamp(9px, 4%, 19px) 12px;
  background: linear-gradient(108deg, var(--console-selection-bg), transparent 78%), var(--console-drawer);
  border-bottom: 1px solid var(--console-line);
}
.drawer-header-copy { min-width: 0; }
.drawer-category { margin: 0; font-size: 11px; color: var(--console-muted); overflow-wrap: anywhere; }
.drawer-title { margin: 3px 0 6px; font-size: clamp(15px, 1.65vw, 20px); line-height: 1.3; overflow-wrap: anywhere; }
.drawer-header-status { display: flex; gap: 5px 10px; flex-wrap: wrap; align-items: center; font-size: 11px; color: var(--console-muted); }
.drawer-close { flex: none; }
.drawer-content { padding: 12px clamp(9px, 4%, 19px) 24px; display: grid; gap: 15px; min-width: 0; }
.drawer-banner { border-left: 2px solid var(--console-warning); padding: 6px 9px; color: #ffd59b; background: var(--console-warning-bg); font-size: 12px; line-height: 1.45; overflow-wrap: anywhere; }
.drawer-banner-error { border-color: var(--console-danger); color: #ffb6b3; background: var(--console-danger-bg); }
.drawer-banner-auth_expired { border-color: #cc9fff; color: #e3c8ff; background: #b078ff17; }
.drawer-kpis {
  display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
  margin: 0; border: 1px solid var(--console-line); border-radius: 6px; overflow: hidden;
}
.drawer-kpi { min-width: 0; padding: 7px 10px; background: rgb(148 163 184 / .045); }
.drawer-kpi:nth-child(even) { border-inline-start: 1px solid var(--console-line); }
.drawer-kpi:nth-child(n + 3) { border-block-start: 1px solid var(--console-line); }
.drawer-kpi dt { font-size: 11px; color: var(--console-muted); overflow-wrap: anywhere; }
.drawer-kpi dd { margin: 3px 0 0; line-height: 1.2; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.drawer-kpi strong { color: var(--drawer-kpi-ink, var(--console-ink)); font-size: clamp(16px, 1.7vw, 23px); font-weight: 610; }
.drawer-kpi small { display: block; margin-top: 3px; font-size: 10px; color: var(--console-muted); }
.drawer-kpi[data-value-tone="money"] { --drawer-kpi-ink: var(--console-revenue); }
.drawer-kpi[data-tone="warn"] { --drawer-kpi-ink: var(--console-warning); }
.drawer-kpi[data-tone="error"] { --drawer-kpi-ink: var(--console-danger); }
.drawer-kpi[data-tone="auth_expired"] { --drawer-kpi-ink: #dbb6ff; }
.drawer-kpi[data-tone="stale"] { --drawer-kpi-ink: var(--console-muted); }
.drawer-actions { display: flex; gap: 5px; align-items: stretch; min-width: 0; }
.drawer-actions > .btn { min-width: 0; flex: 0 1 auto; padding: 6px 8px; border-radius: 4px; text-align: center; overflow-wrap: anywhere; }
.drawer-actions > .drawer-action-primary { margin-inline-end: 1px; }
.drawer-link { display: grid; align-content: center; text-decoration: none; }
.drawer-more { position: relative; flex-shrink: 0; }
.drawer-more > summary { list-style: none; white-space: nowrap; padding: 6px; height: 100%; border-radius: 4px; }
.drawer-more > summary::-webkit-details-marker { display: none; }
.drawer-menu {
  display: grid; position: absolute; z-index: 1; top: calc(100% + 4px); right: 0; min-width: max(130px, 100%); max-width: min(210px, 85vw);
  padding: 4px; background: #132a3a; border: 1px solid var(--console-line, #294759); border-radius: 5px; box-shadow: 0 8px 20px #040a1266;
}
.drawer-menu :is(a, button) {
  padding: 7px 9px; border: 0; border-radius: 3px; color: inherit; background: transparent; text-align: left;
  text-decoration: none; font: inherit; font-size: 12px; cursor: pointer;
}
.drawer-menu :is(a, button):is(:hover, :focus-visible) { background: #75daff1c; }
.drawer-menu button:disabled { opacity: .5; cursor: default; }
.drawer-action-feedback { margin: 5px 0 0; font-size: 12px; color: #89dac3; overflow-wrap: anywhere; }
.drawer-action-feedback.is-error { color: #ffaca8; }
.drawer-section { min-width: 0; border-top: 1px solid var(--console-line); padding-top: 10px; }
.drawer-section h4 { font-size: 13px; color: var(--console-ink); margin: 0 0 7px; }
.drawer-section-heading { display: flex; justify-content: space-between; align-items: center; gap: 7px; margin-bottom: 6px; }
.drawer-section-heading h4 { margin: 0; }
.drawer-metrics { margin: 0; }
.drawer-metric { display: grid; grid-template-columns: minmax(0, .9fr) minmax(0, 1.1fr); gap: 5px 8px; padding: 5px 4px; border-bottom: 1px solid rgb(148 163 184 / .09); font-size: 12px; }
.drawer-metric:nth-child(even) { background: rgb(148 163 184 / .03); }
.drawer-metric dt { color: var(--console-muted); overflow-wrap: anywhere; }
.drawer-metric dd { margin: 0; color: var(--console-ink); text-align: right; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.drawer-metric [data-value-tone="money"] { color: var(--console-revenue); }
.drawer-metric [data-value-tone="zero"] { color: var(--console-zero); }
.drawer-metric small { margin-inline-start: 4px; }
.drawer-diagnostic :deep(.collection-diagnostics) { border-top: 0; border-bottom-color: #2a45584d; }
.drawer-diagnostic-facts { margin-top: 4px; }
.drawer-error { margin-top: 8px; }
.drawer-events { margin: 0; padding: 0; list-style: none; }
.drawer-event { padding: 6px 0; border-bottom: 1px solid #2a45584d; }
.drawer-event-meta { display: flex; align-items: baseline; flex-wrap: wrap; gap: 3px 7px; font-size: 11px; color: #ffd09a; }
.drawer-event-meta time { margin-left: auto; color: var(--console-muted); font-variant-numeric: tabular-nums; }
.drawer-event[data-incident-status="active"][data-level="error"] .drawer-event-meta { color: #ffb6b3; }
.drawer-event[data-incident-status="resolved"] .drawer-event-meta { color: #8fafaa; }
.drawer-event[data-incident-status="resolved"] p { color: #96abb8; }
.drawer-event-dismissed { color: var(--console-muted); }
.drawer-event p, .drawer-empty { margin: 3px 0 0; font-size: 12px; overflow-wrap: anywhere; }
.drawer-empty { color: var(--console-muted); }
</style>
