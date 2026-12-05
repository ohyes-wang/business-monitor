<script setup lang="ts">
import { computed, ref, watch } from "vue";
import AgencyTrendDialog from "./AgencyTrendDialog.vue";
import type { CollectionFeedbackMap } from "../services/collectionFeedback";
import {
  agencyBalanceTrend, agencyTrendHistory, agencyTrendOptions, getAgencyTrendSeries,
  type AgencyTrendChoice, type AgencyTrendSeries,
} from "../services/agencyTrend";
import { sampleHistoryRuns, splitHistoryRuns } from "../services/metricHistory";
import type { HistoryPoint, ModuleSnapshot, ModuleStatus } from "../types/contract";

const props = defineProps<{
  modules: ModuleSnapshot[];
  selectedModuleId: string | null;
  drawerModuleId?: string | null;
  active: boolean;
  feedback?: CollectionFeedbackMap;
  choices: AgencyTrendChoice[];
  readHistory: (moduleId: string, key: string) => HistoryPoint[];
}>();

const emit = defineEmits<{
  (e: "select", moduleId: string, metricKey?: string): void;
  (e: "apply-overlays", choices: string[]): void;
}>();

const statuses: Record<ModuleStatus, string> = {
  ok: "正常", warn: "预警", error: "故障", auth_expired: "凭证失效", stale: "陈旧",
};
const daySeconds = 24 * 60 * 60;
const numberFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const pickerOpen = ref(false);

const rows = computed(() => props.modules.map((module) => ({ module, series: getAgencyTrendSeries(module, props.choices) })));
const legend = computed(() => {
  const primaryKeys = new Set(rows.value.map(({ series }) => series.find(({ style }) => style.id === "balance")?.keys[0]));
  const labels: string[] = [agencyBalanceTrend.shortLabel];
  if (primaryKeys.has("withdrawable_wage")) labels.push("提现工资");
  if (primaryKeys.has("total_score")) labels.push("总积分");
  return [
    { ...agencyBalanceTrend, shortLabel: labels.join(" / ") },
    ...agencyTrendOptions.filter(({ id }) => props.choices.includes(id)),
  ];
});
const trendOptions = computed(() => {
  const supported = props.modules.map((module) => getAgencyTrendSeries(module, agencyTrendOptions.map(({ id }) => id)));
  return agencyTrendOptions.map((option) => ({
    ...option, platformCount: supported.filter((series) => series.some(({ style }) => style.id === option.id)).length,
  }));
});

function applyChoices(selection: string[]) {
  emit("apply-overlays", selection);
  pickerOpen.value = false;
}

watch(() => props.active, (active) => {
  if (!active) pickerOpen.value = false;
});

function sparkline(module: ModuleSnapshot, series: AgencyTrendSeries[]) {
  const cutoff = Date.now() / 1000 - daySeconds;
  const data = series.map((entry) => {
    const points = agencyTrendHistory(entry, (key) => props.readHistory(module.module_id, key))
      .filter((point) => point.recorded_at >= cutoff);
    const runs = splitHistoryRuns(points, { sampled: false, daily: false, pollIntervalSec: module.poll_interval_sec });
    return { ...entry, runs, points: runs.flat() };
  });
  const available = data.filter(({ points }) => points.length > 0);
  const first = Math.min(...available.map(({ points }) => points[0].recorded_at));
  const last = Math.max(...available.map(({ points }) => points[points.length - 1].recorded_at));
  const traces = available.map(({ style, points, runs }) => {
    const values = points.map(({ numeric_value }) => numeric_value);
    const min = Math.min(...values);
    const max = Math.max(...values);
    const styleIndex = style.id === "balance" ? 0 : 1 + agencyTrendOptions.findIndex(({ id }) => id === style.id);
    const baseline = [12, 6, 16, 9, 19, 22][styleIndex];
    const offset = [0, -1.6, 1.6, -.8, 2.4, -.4][styleIndex];
    const segments = sampleHistoryRuns(runs, 96).map((run) => {
      const xy = run.map((point) => ({
        x: first === last ? 77 : 2 + 76 * (point.recorded_at - first) / (last - first),
        y: max === min ? baseline : 20 + offset - 15 * (point.numeric_value - min) / (max - min),
      }));
      const line = xy.map(({ x, y }) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
      return { time: run[0].recorded_at, start: xy[0], single: xy.length === 1, line, area: `${xy[0].x},24 ${line} ${xy[xy.length - 1].x},24` };
    });
    return { style, segments };
  });
  const latest = data.map(({ label, unit, points }) => {
    const point = points[points.length - 1];
    return point ? `${label} ${numberFormat.format(point.numeric_value)}${unit ? ` ${unit}` : ""}` : `${label} 暂无历史数据`;
  }).join("\n");
  return { traces, latest };
}

const ledgerRows = computed(() => rows.value.map(({ module, series }) => ({
  module, spark: sparkline(module, series), key: series.find(({ style }) => style.id === "balance")?.keys[0],
})));
</script>

<template>
  <div class="agency-trend-controls">
    <div class="agency-trend-legend" aria-label="趋势图例">
      <span v-for="style in legend" :key="style.id" :style="{ '--agency-trend-color': style.color }">{{ style.shortLabel }}</span>
    </div>
    <button type="button" class="agency-trend-picker" aria-haspopup="dialog" @click="pickerOpen = true">指标叠加</button>
  </div>
  <div class="agency-rows" role="region" aria-label="平台列表">
    <div class="agency-labels"><span>平台</span><span>近 24 小时</span><span>状态</span></div>
    <button
      v-for="{ module, spark, key } in ledgerRows"
      :key="module.module_id"
      type="button"
      class="agency-row"
      :data-agency-id="module.module_id"
      :data-drawer-selected="drawerModuleId === module.module_id ? '' : undefined"
      :data-collecting-result="feedback?.[module.module_id]?.id"
      :data-status="module.status"
      :aria-pressed="selectedModuleId === module.module_id"
      @click="emit('select', module.module_id, key)"
    >
      <strong :title="module.name">{{ module.name }}</strong>
      <span class="agency-trace" :title="spark.latest || undefined">
        <svg v-if="spark.traces.length" viewBox="0 0 80 24" preserveAspectRatio="none" class="agency-spark" aria-hidden="true">
          <g v-for="trace in spark.traces" :key="trace.style.id" :data-trend="trace.style.id" :style="{ color: trace.style.color }">
            <template v-for="segment in trace.segments" :key="segment.time">
              <circle v-if="segment.single" :cx="segment.start.x" :cy="segment.start.y" r="1.65" />
              <template v-else>
                <polygon v-if="trace.style.id === 'balance'" :points="segment.area" />
                <polyline :points="segment.line" :stroke-dasharray="trace.style.dash" vector-effect="non-scaling-stroke" />
              </template>
            </template>
          </g>
        </svg>
        <span v-else class="agency-spark-empty" aria-label="历史样本不足">—</span>
      </span>
      <span class="agency-state" :title="module.summary.alert_dismissed ? undefined : module.summary.alert_msg || undefined">
        {{ statuses[module.status] }}
      </span>
    </button>
  </div>
  <AgencyTrendDialog :visible="pickerOpen" :selected="choices" :options="trendOptions" @close="pickerOpen = false" @apply="applyChoices" />
</template>

<style scoped>
.agency-row[data-collecting-result] .agency-state { color: #c4f2fd; }
.agency-labels,
.agency-row {
  display: grid;
  grid-template-columns: minmax(0, 1.36fr) minmax(38px, 1.08fr) minmax(56px, .56fr);
  gap: clamp(5px, .65vw, 11px);
  align-items: center;
  padding-inline: 7px 3px;
}
.agency-rows { display: flex; flex-direction: column; max-height: 300px; overflow: auto; overscroll-behavior: contain; scrollbar-width: thin; scrollbar-color: var(--console-scroll, #456275) transparent; }
.agency-labels { position: sticky; z-index: 1; top: 0; flex: 0 0 22px; border-bottom: 1px solid var(--console-line); background: var(--console-card); color: var(--console-muted); font-size: 11px; }
.agency-trend-controls { display: flex; flex: none; align-items: center; justify-content: space-between; gap: 2px 8px; margin-bottom: 2px; }
.agency-trend-legend { display: flex; min-width: 0; flex-wrap: wrap; align-items: center; gap: 3px 8px; color: var(--console-muted); font-size: 11px; }
.agency-trend-legend span { white-space: nowrap; }
.agency-trend-legend span::before { content: ""; display: inline-block; width: 8px; margin: 0 4px 3px 0; border-bottom: 1px dashed var(--agency-trend-color); }
.agency-trend-legend span:first-child::before { border-bottom-style: solid; }
.agency-trend-picker { min-height: 23px; padding: 1px 6px; border: 1px solid var(--console-line); border-radius: 3px; background: transparent; color: var(--console-ink); font: inherit; font-size: 11px; white-space: nowrap; cursor: pointer; }
.agency-trend-picker:hover { border-color: var(--console-cyan); background: #75daff12; }
.agency-trend-picker:focus-visible { outline: 1px solid var(--console-cyan); outline-offset: 2px; }
.agency-row {
  flex: 0 0 auto; width: 100%; min-height: 28px; padding-block: 3px; border: 0; border-bottom: 1px solid #36556b82;
  background: transparent; color: var(--console-ink); text-align: left; cursor: pointer;
  transition: background-color .18s ease;
}
.agency-row:last-child { border-bottom: 0; }
.agency-row:hover, .agency-row[aria-pressed="true"] { background: #38bdf810; }
.agency-row[data-drawer-selected] { background: var(--console-selection-bg); box-shadow: inset 3px 0 var(--console-selection); }
.agency-row[data-drawer-selected] strong { color: var(--console-ink); font-weight: 700; }
.agency-row:focus-visible { outline: 1px solid var(--console-cyan); outline-offset: -1px; }
.agency-row strong { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13px; font-weight: 570; }
.agency-trace { display: grid; align-items: center; min-width: 0; }
.agency-spark { display: block; width: 100%; height: 18px; }
.agency-spark circle { fill: currentColor; }
.agency-spark polygon { fill: currentColor; opacity: .13; }
.agency-spark polyline { fill: none; stroke: currentColor; stroke-width: 1.15px; stroke-linejoin: round; }
.agency-spark-empty { color: var(--console-muted); font-size: 11px; text-align: center; }
.agency-state { color: var(--console-muted); font-size: 11px; white-space: nowrap; }
.agency-state::before { content: ""; display: inline-block; width: 5px; height: 5px; margin: 0 5px 2px 0; border-radius: 50%; background: var(--console-cyan); }
.agency-row[data-status="warn"] .agency-state { color: var(--console-amber); }
.agency-row[data-status="warn"] .agency-state::before { background: var(--console-amber); }
.agency-row[data-status="error"] .agency-state { color: #ff9b8c; }
.agency-row[data-status="error"] .agency-state::before { background: #ff9b8c; }
.agency-row[data-status="auth_expired"] .agency-state { color: #d6baff; }
.agency-row[data-status="auth_expired"] .agency-state::before { background: #d6baff; }
.agency-row[data-status="stale"] .agency-state::before { background: var(--console-muted); }
@media (max-width: 979px), (max-height: 819px) {
  .agency-rows { overscroll-behavior: auto; }
}
@media (prefers-reduced-motion: reduce) {
  .agency-row { transition: none; }
}
</style>
