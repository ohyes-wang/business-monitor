<script setup lang="ts">
import { statusLabels } from "../services/statusLabels";
import { computed, ref, useId, watch } from "vue";
import { localCalendarDay, sampleHistoryRuns, splitHistoryRuns } from "../services/metricHistory";
import { trendAxisTicks, trendValueFormatter } from "../services/trendValues";
import type { HistoryPoint, Incident, IncidentWindow } from "../types/contract";
import ChartIncidentBands from "./ChartIncidentBands.vue";
import TrendYAxis from "./TrendYAxis.vue";

const props = defineProps<{
  points: HistoryPoint[];
  sampleCount?: number;
  metricKeys: string[];
  metricLabels?: Record<string, string>;
  selectedKey: string;
  unit?: string | null;
  pollIntervalSec?: number;
  loading: boolean;
  daily?: boolean;
  overview?: boolean;
  hours?: number;
  incidentWindow?: IncidentWindow | null;
}>();

const emit = defineEmits<{
  (e: "select-key", key: string): void;
  (e: "select-incident", incident: Incident): void;
}>();

const hoveredIndex = ref<number | null>(null);
watch(() => [props.points, props.selectedKey, props.daily], () => { hoveredIndex.value = null; });

const WIDTH = 340;
const HEIGHT = 120;
const PAD_LEFT = 10;
const PAD_RIGHT = 10;
const PAD_TOP = 14;
const PAD_BOTTOM = 16;
const chartId = useId();
const bands = ref<InstanceType<typeof ChartIncidentBands>>();

type NumericPoint = HistoryPoint & { numeric_value: number };

interface PlotPoint {
  x: number;
  y: number;
  value: number;
  recordedAt: number;
  status: string;
}

const timeline = computed(() => props.points.filter((point) => Number.isFinite(point.recorded_at)));
const numericPoints = computed(() => timeline.value.filter(
  (point): point is NumericPoint => point.numeric_value !== null && Number.isFinite(point.numeric_value),
));

const stats = computed(() => {
  const pts = numericPoints.value;
  if (pts.length === 0) return null;
  let min = pts[0].numeric_value;
  let max = min;
  for (const point of pts) {
    min = Math.min(min, point.numeric_value);
    max = Math.max(max, point.numeric_value);
  }
  return { min, max, latest: pts[pts.length - 1].numeric_value, count: pts.length };
});

const yDomain = computed(() => {
  const { min, max } = stats.value ?? { min: 0, max: 0 };
  return { bottom: props.daily ? Math.min(0, min) : min, top: props.daily ? Math.max(0, max) : max };
});
const formatValue = computed(() => trendValueFormatter(props.selectedKey, props.unit, props.daily));
const yTicks = computed(() => stats.value ? trendAxisTicks(yDomain.value.bottom, yDomain.value.top, formatValue.value) : []);

function verticalPosition(value: number): number {
  const plotH = HEIGHT - PAD_TOP - PAD_BOTTOM;
  const { top, bottom } = yDomain.value;
  return top === bottom ? PAD_TOP + plotH / 2 : PAD_TOP + (1 - (value - bottom) / (top - bottom)) * plotH;
}

function position(seconds: number): number {
  return props.daily ? localCalendarDay(seconds) : seconds;
}

function horizontalPosition(seconds: number): number {
  const range = props.incidentWindow;
  if (range) return PAD_LEFT + Math.max(0, Math.min(1, (seconds - range.start_at) / (range.end_at - range.start_at))) * (WIDTH - PAD_LEFT - PAD_RIGHT);
  const points = timeline.value;
  if (!points.length) return WIDTH / 2;
  const start = position(points[0].recorded_at);
  const end = position(points[points.length - 1].recorded_at);
  return end === start ? WIDTH / 2 : PAD_LEFT + (position(seconds) - start) / (end - start) * (WIDTH - PAD_LEFT - PAD_RIGHT);
}

const plotRuns = computed(() => {
  const gapStarts = props.daily ? [] : (props.incidentWindow?.intervals ?? [])
    .filter((interval) =>
      ["finance_metrics_partial", "finance_metrics_unavailable"].includes(interval.incident.fingerprint)
      && interval.metric_keys.includes(props.selectedKey)
    ).map((interval) => interval.start_at).sort((left, right) => left - right);
  const sampled = props.sampleCount !== undefined;
  const runs = splitHistoryRuns(timeline.value, {
    sampled, daily: !!props.daily, pollIntervalSec: props.pollIntervalSec, gapStarts,
  });
  return (sampled ? runs : sampleHistoryRuns(runs)).map((run) => run.map((p): PlotPoint => ({
      x: Number(horizontalPosition(p.recorded_at).toFixed(2)),
      y: Number(verticalPosition(p.numeric_value).toFixed(2)),
      value: p.numeric_value,
      recordedAt: p.recorded_at,
      status: p.status,
  })));
});
const plotPoints = computed(() => plotRuns.value.flat());

const warningPoint = computed(() => {
  if (!props.overview || props.daily) return null;
  const warning = [...timeline.value].reverse().find((point) => point.status === "warn" || point.status === "error");
  return warning ? {
    x: horizontalPosition(warning.recorded_at),
    y: warning.numeric_value === null ? PAD_TOP + 5 : verticalPosition(warning.numeric_value),
  } : null;
});

const tickLabels = computed(() => {
  if (!props.incidentWindow && (!props.overview || !timeline.value.length)) return [];
  const points = timeline.value;
  const first = props.incidentWindow?.start_at ?? points[0].recorded_at;
  const last = props.incidentWindow?.end_at ?? points[points.length - 1].recorded_at;
  const formatter = new Intl.DateTimeFormat("zh-CN", props.daily || (props.hours ?? 24) > 24
    ? { month: "numeric", day: "numeric" }
    : { hour: "2-digit", minute: "2-digit", hour12: false });
  return [...new Set((first === last ? [first] : [0, .25, .5, .75, 1].map((ratio) => first + ratio * (last - first)))
    .map((seconds) => formatter.format(seconds * 1000)))];
});

const plotSegments = computed(() => {
  const baseY = props.daily ? verticalPosition(0) : HEIGHT - PAD_BOTTOM;
  return plotRuns.value.map((run) => {
    const line = run.map((point) => `${point.x},${point.y}`).join(" ");
    return { line, area: `${run[0].x},${baseY} ${line} ${run[run.length - 1].x},${baseY}`, single: run.length === 1 ? run[0] : null };
  });
});

const hoveredPoint = computed(() => {
  if (hoveredIndex.value === null) return null;
  return plotPoints.value[hoveredIndex.value] || null;
});

// 长周期在一条折线上拾取最近点，避免为每个像素样本创建 SVG 节点和监听器。
const densePlot = computed(() => props.sampleCount !== undefined && plotPoints.value.length > 128);
function trackDensePoint(event: PointerEvent) {
  if (!densePlot.value) return;
  const rect = (event.currentTarget as SVGSVGElement).getBoundingClientRect();
  if (!rect.width) return;
  const target = (event.clientX - rect.left) / rect.width * WIDTH;
  const points = plotPoints.value;
  let low = 0;
  let high = points.length - 1;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    if (points[mid].x < target) low = mid + 1;
    else high = mid;
  }
  const nearest = low > 0 && Math.abs(points[low - 1].x - target) < Math.abs(points[low].x - target) ? low - 1 : low;
  hoveredIndex.value = Math.abs(points[nearest].x - target) <= 6 ? nearest : null;
}

</script>

<template>
  <div class="trend-box" :class="{ 'overview-trend': overview }">
    <div v-if="metricKeys.length || stats" class="trend-toolbar">
      <div v-if="metricKeys.length" class="trend-keys">
        <button
          v-for="k in metricKeys"
          :key="k"
          type="button"
          class="btn-xs"
          :class="{ 'btn-key-active': k === selectedKey }"
          :aria-pressed="k === selectedKey"
          @click="emit('select-key', k)"
        >
          {{ metricLabels?.[k] ?? k }}
        </button>
      </div>
      <div v-if="stats" class="trend-stats">
        <span>最新 {{ formatValue(stats.latest) }}</span>
        <span>最小 {{ formatValue(stats.min) }}</span>
        <span>最大 {{ formatValue(stats.max) }}</span>
        <span v-if="daily">{{ stats.count }} 天</span>
        <span v-if="sampleCount !== undefined">{{ sampleCount }} 个原始样本</span>
        <span v-else-if="!daily">{{ stats.count }} 个样本</span>
      </div>
    </div>

    <div v-if="loading" class="muted-text">加载历史趋势中…</div>
    <div v-else-if="plotPoints.length === 0 && !warningPoint && !incidentWindow" class="muted-text">暂无可绘制的数值样本</div>
    <div v-else class="trend-plot-frame">
      <TrendYAxis :ticks="yTicks" :top="PAD_TOP / HEIGHT * 100" :bottom="(HEIGHT - PAD_BOTTOM) / HEIGHT * 100" />
      <div class="trend-svg-wrap incident-chart-wrap">
        <span v-if="!plotPoints.length && !warningPoint" class="trend-empty-hint">暂无可绘制的数值样本</span>
        <svg :viewBox="`0 0 ${WIDTH} ${HEIGHT}`" class="trend-svg" preserveAspectRatio="none" role="img" aria-label="历史采集曲线"
          @pointermove="trackDensePoint" @pointerleave="hoveredIndex = null" @click="bands?.pickAt($event)">
          <defs v-if="overview">
            <linearGradient :id="`${chartId}-area`" x1="0" x2="0" y1="0" y2="1">
              <stop offset="0" stop-color="#7adfff" stop-opacity=".32" />
              <stop offset=".55" stop-color="#50afd8" stop-opacity=".12" />
              <stop offset="1" stop-color="#4c9bbd" stop-opacity=".02" />
            </linearGradient>
            <linearGradient v-if="warningPoint" :id="`${chartId}-line`" gradientUnits="userSpaceOnUse" :x1="PAD_LEFT" :x2="WIDTH - PAD_RIGHT" y1="0" y2="0">
              <stop offset="0" stop-color="#79dcff" />
              <stop :offset="Math.max(0, (warningPoint.x - PAD_LEFT - 35) / (WIDTH - PAD_LEFT - PAD_RIGHT))" stop-color="#79dcff" />
              <stop :offset="(warningPoint.x - PAD_LEFT) / (WIDTH - PAD_LEFT - PAD_RIGHT)" stop-color="#ffbb64" />
              <stop :offset="Math.min(1, (warningPoint.x - PAD_LEFT + 42) / (WIDTH - PAD_LEFT - PAD_RIGHT))" stop-color="#79dcff" />
            </linearGradient>
          </defs>
          <g v-if="overview || yTicks.length" class="overview-grid">
            <line v-for="y in [PAD_TOP, (PAD_TOP + HEIGHT - PAD_BOTTOM) / 2, HEIGHT - PAD_BOTTOM]" :key="y" :x1="PAD_LEFT" :x2="WIDTH - PAD_RIGHT" :y1="y" :y2="y" />
            <template v-if="overview">
              <line v-for="i in 5" :key="`v${i}`" :x1="PAD_LEFT + (i - 1) * (WIDTH - PAD_LEFT - PAD_RIGHT) / 4" :x2="PAD_LEFT + (i - 1) * (WIDTH - PAD_LEFT - PAD_RIGHT) / 4" :y1="PAD_TOP" :y2="HEIGHT - PAD_BOTTOM" />
            </template>
          </g>
          <line
            v-if="daily || (!overview && !yTicks.length)"
            :x1="PAD_LEFT"
            :y1="daily ? verticalPosition(0) : HEIGHT / 2"
            :x2="WIDTH - PAD_RIGHT"
            :y2="daily ? verticalPosition(0) : HEIGHT / 2"
            class="trend-baseline"
          />
          <template v-for="(segment, idx) in plotSegments" :key="idx">
            <circle v-if="segment.single" :cx="segment.single.x" :cy="segment.single.y" r="2.4" class="trend-dot trend-isolated-dot" />
            <template v-else>
              <polygon :points="segment.area" class="trend-area" :style="overview ? { fill: `url(#${chartId}-area)` } : undefined" />
              <polyline :points="segment.line" class="trend-line" :style="overview && warningPoint ? { stroke: `url(#${chartId}-line)` } : undefined" vector-effect="non-scaling-stroke" />
            </template>
          </template>
          <g v-if="warningPoint" class="overview-warning">
            <line :x1="warningPoint.x" :x2="warningPoint.x" :y1="warningPoint.y" :y2="HEIGHT - PAD_BOTTOM" vector-effect="non-scaling-stroke" />
          </g>
          <circle
            v-for="(pt, idx) in densePlot ? [] : plotPoints"
            :key="idx"
            :cx="pt.x"
            :cy="pt.y"
            :r="hoveredIndex === idx ? 4.5 : plotPoints.length === 1 ? 4 : 2.4"
            class="trend-dot"
            :class="{ 'overview-dot': overview && plotPoints.length > 1 && hoveredIndex !== idx }"
            @mouseenter="hoveredIndex = idx"
            @mouseleave="hoveredIndex = null"
          />
          <circle v-if="densePlot && hoveredPoint" :cx="hoveredPoint.x" :cy="hoveredPoint.y" r="4.5" class="trend-dot" />
        </svg>
        <ChartIncidentBands v-if="incidentWindow" ref="bands" :timeline="incidentWindow"
          :series="[{ label: metricLabels?.[selectedKey] ?? '当前指标', keys: [selectedKey] }]"
          @select="emit('select-incident', $event)" />
        <span
          v-if="warningPoint"
          class="overview-warning-dot"
          :style="{ left: `${warningPoint.x / WIDTH * 100}%`, top: `${warningPoint.y / HEIGHT * 100}%` }"
          aria-hidden="true"
        ></span>
        <div v-if="hoveredPoint" class="trend-tooltip">
          {{ daily
            ? new Date(hoveredPoint.recordedAt * 1000).toLocaleDateString("zh-CN")
            : new Date(hoveredPoint.recordedAt * 1000).toLocaleString("zh-CN", { hour12: false }) }}
          · {{ formatValue(hoveredPoint.value) }}（{{ statusLabels[hoveredPoint.status] ?? '未知状态' }}）
        </div>
      </div>
      <div v-if="tickLabels.length > 1" class="overview-ticks" aria-hidden="true">
        <span v-for="label in tickLabels" :key="label">{{ label }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.trend-plot-frame { display: grid; grid-template-columns: max-content minmax(0, 1fr); }
.trend-plot-frame > .trend-svg-wrap { grid-area: 1 / 2; min-width: 0; }
.incident-chart-wrap { position: relative; }
.trend-stats { flex-wrap: wrap; font-variant-numeric: tabular-nums; }
.trend-stats > span { min-width: 0; overflow-wrap: anywhere; }
.trend-tooltip { max-width: min(95%, 480px); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.trend-empty-hint { position: absolute; inset: 0; display: grid; place-items: center; color: #adc8dc; pointer-events: none; }
.overview-trend { flex: 1 0 auto; min-height: 0; background: transparent; border: 0; border-radius: 0; padding: 0; gap: 2px; }
.overview-trend .trend-toolbar { justify-content: end; }
.overview-trend .trend-stats { color: #adc8dc; }
.overview-trend > .trend-plot-frame { flex: 1 0 auto; grid-template-rows: minmax(var(--dashboard-plot-min-height, 125px), 1fr) auto; }
.overview-trend .trend-plot-frame > .trend-svg-wrap { height: 100%; }
.overview-trend > .muted-text { flex: 1 0 var(--dashboard-plot-min-height, 125px); }
.overview-trend > .muted-text { display: grid; place-items: center; color: var(--console-muted, #adc8dc); background: #0b18245e; border-radius: 6px; }
.overview-trend .trend-line { stroke: #79dcff; filter: drop-shadow(0 0 3px #6acdfb60); }
.overview-grid { stroke: #284a5c; stroke-width: .7; opacity: .64; }
.overview-grid line { vector-effect: non-scaling-stroke; }
.overview-dot { opacity: 0; }
.trend-isolated-dot { pointer-events: none; }
.overview-warning line { stroke: #ffbb64; stroke-dasharray: 2 3; opacity: .72; }
.overview-warning-dot { position: absolute; pointer-events: none; width: 7px; height: 7px; border: 1px solid #ffbb64; border-radius: 50%; transform: translate(-50%, -50%); background: #0d1a26; box-shadow: 0 0 6px #ffbb648a; }
.overview-ticks { grid-area: 2 / 2; display: flex; justify-content: space-between; gap: 4px; margin: -9px 2.94118% 0; color: #a9c6da; font-size: 11px; }
</style>
