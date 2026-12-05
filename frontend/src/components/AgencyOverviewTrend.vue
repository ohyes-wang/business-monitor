<script setup lang="ts">
import { computed, ref, useId, watch } from "vue";
import { localCalendarDay, sampleHistoryRuns, splitHistoryRuns } from "../services/metricHistory";
import { trendAxisTicks, trendValueFormatter } from "../services/trendValues";
import type { HistoryPoint, Incident, IncidentWindow } from "../types/contract";
import ChartIncidentBands from "./ChartIncidentBands.vue";
import TrendYAxis from "./TrendYAxis.vue";

interface OverviewSeries {
  id: string;
  keys?: string[];
  label: string;
  unit: string;
  color: string;
  dash?: string;
  points: HistoryPoint[];
  sampleCount?: number;
  unavailable?: boolean;
}

type NumericPoint = HistoryPoint & { numeric_value: number };

const props = defineProps<{
  series: OverviewSeries[];
  loading: boolean;
  hours: number;
  pollIntervalSec?: number;
  daily?: boolean;
  incidentWindow?: IncidentWindow | null;
}>();
const emit = defineEmits<{ "select-incident": [incident: Incident] }>();
const incidentSeries = computed(() => props.series.map(({ label, keys, color }) => ({ label, keys: keys ?? [], color })));

const WIDTH = 340;
const HEIGHT = 120;
const LEFT = 10;
const RIGHT = 330;
const TOP = 14;
const BOTTOM = 104;
const gradientId = `${useId()}-agency-balance`;
const hoverX = ref<number | null>(null);
const bands = ref<InstanceType<typeof ChartIncidentBands>>();
const daily = computed(() => Boolean(props.daily));
const timePosition = (seconds: number) => daily.value && !props.incidentWindow ? localCalendarDay(seconds) : seconds;

function isNumeric(point: HistoryPoint): point is NumericPoint {
  return point.numeric_value !== null && Number.isFinite(point.numeric_value);
}

const displaySeries = computed(() => props.series.map((series) => {
  const timeline = series.points.filter((point) => Number.isFinite(point.recorded_at));
  const samples = timeline.filter(isNumeric);
  let min = Infinity;
  let max = -Infinity;
  for (const point of samples) {
    min = Math.min(min, point.numeric_value);
    max = Math.max(max, point.numeric_value);
  }
  const latest = samples[samples.length - 1];
  const runs = splitHistoryRuns(timeline, {
    daily: daily.value, sampled: series.sampleCount !== undefined, pollIntervalSec: props.pollIntervalSec,
  });
  const format = trendValueFormatter(series.keys?.[0] ?? "", series.unit, daily.value);
  return {
    ...series, timeline, latest, runs, format,
    low: daily.value ? Math.min(0, min) : min,
    high: daily.value ? Math.max(0, max) : max,
  };
}));
const plottedSeries = computed(() => displaySeries.value.filter(({ latest }) => latest !== undefined));
const reference = computed(() => plottedSeries.value.find(({ id }) => id === "balance") ?? plottedSeries.value[0]);
const yTicks = computed(() => {
  const series = reference.value;
  return series ? trendAxisTicks(series.low, series.high, series.format) : [];
});

const domain = computed(() => {
  if (props.incidentWindow) return { start: props.incidentWindow.start_at, end: props.incidentWindow.end_at };
  let start = Infinity;
  let end = -Infinity;
  for (const { timeline } of displaySeries.value) {
    if (!timeline.length) continue;
    start = Math.min(start, timePosition(timeline[0].recorded_at));
    end = Math.max(end, timePosition(timeline[timeline.length - 1].recorded_at));
  }
  return { start, end };
});

function horizontalPosition(seconds: number) {
  const { start, end } = domain.value;
  return end <= start ? WIDTH / 2 : LEFT + (timePosition(seconds) - start) * (RIGHT - LEFT) / (end - start);
}

const traces = computed(() => plottedSeries.value.map((series, index) => {
  const { id, low, high, runs, dash, color } = series;
  const lines: string[] = [];
  const areas: string[] = [];
  const dots: { x: string; y: string }[] = [];
  // 同时变化的曲线留出少量间距，平线也各有位置。
  const offset = [0, -4, 4, -8, 8, -12][index] ?? 0;
  const isReference = series.id === reference.value?.id;
  const plotTop = isReference ? TOP : TOP + 12 + offset;
  const plotBottom = isReference ? BOTTOM : BOTTOM - 12 + offset;
  for (const run of series.sampleCount === undefined ? sampleHistoryRuns(runs) : runs) {
    const positions = run.map((point) => {
      const ratio = high === low ? .5 : (point.numeric_value - low) / (high - low);
      const y = plotBottom - ratio * (plotBottom - plotTop);
      return { x: horizontalPosition(point.recorded_at).toFixed(2), y: y.toFixed(2) };
    });
    const first = positions[0];
    const last = positions[positions.length - 1];
    if (positions.length === 1) {
      dots.push(first);
      continue;
    }
    const path = positions.map(({ x, y }) => `${x} ${y}`).join(" L ");
    lines.push(`M ${path}`);
    if (id === "balance") areas.push(`M ${first.x} ${BOTTOM} L ${path} L ${last.x} ${BOTTOM} Z`);
  }
  return { id, color, dash, line: lines.join(" "), area: areas.join(" "), dots };
}));

const tickLabels = computed(() => {
  const { start, end } = domain.value;
  if (end <= start) return [];
  const dayAxis = daily.value && !props.incidentWindow;
  const format = new Intl.DateTimeFormat("zh-CN", dayAxis ? { month: "numeric", day: "numeric", timeZone: "UTC" }
    : props.hours > 24 ? { month: "numeric", day: "numeric" } : { hour: "2-digit", minute: "2-digit", hour12: false });
  const ticks = [0, .25, .5, .75, 1].map((ratio) => ({ ratio,
    label: format.format((start + ratio * (end - start)) * (dayAxis ? 86_400_000 : 1000)),
  }));
  return ticks.filter((tick, index) => tick.label !== ticks[index - 1]?.label);
});

function nearestSample(samples: NumericPoint[], time: number): NumericPoint | undefined {
  if (!samples.length || time < timePosition(samples[0].recorded_at) || time > timePosition(samples[samples.length - 1].recorded_at)) return undefined;
  let low = 0;
  let high = samples.length - 1;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    if (timePosition(samples[mid].recorded_at) < time) low = mid + 1;
    else high = mid;
  }
  const right = samples[low];
  const left = samples[low - 1];
  return left && time - timePosition(left.recorded_at) <= timePosition(right.recorded_at) - time ? left : right;
}

function sampleAt(runs: NumericPoint[][], time: number, tolerance: number): NumericPoint | undefined {
  for (const run of runs) {
    if (run.length === 1) {
      if (Math.abs(time - timePosition(run[0].recorded_at)) <= tolerance) return run[0];
    } else {
      const point = nearestSample(run, time);
      if (point) return point;
    }
  }
  return undefined;
}

const hoverSamples = computed(() => {
  if (hoverX.value === null) return [];
  const { start, end } = domain.value;
  const time = start + (hoverX.value - LEFT) * (end - start) / (RIGHT - LEFT);
  const tolerance = 3 * (end - start) / (RIGHT - LEFT);
  return displaySeries.value.flatMap((series) => {
    const point = sampleAt(series.runs, time, tolerance);
    if (!point) return [];
    const date = new Date(point.recorded_at * 1000);
    return [{ id: series.id, label: series.label, color: series.color, value: series.format(point.numeric_value),
      time: daily.value ? date.toLocaleDateString("zh-CN") : date.toLocaleString("zh-CN", { hour12: false }) }];
  });
});

function trackPointer(event: PointerEvent) {
  const element = event.currentTarget;
  if (!(element instanceof SVGSVGElement)) return;
  const box = element.getBoundingClientRect();
  const x = (event.clientX - box.left) * WIDTH / box.width;
  hoverX.value = x < LEFT || x > RIGHT ? null : x;
}

watch(() => [props.series, props.hours, props.daily], () => { hoverX.value = null; });
</script>

<template>
  <div class="agency-overview" data-agency-overview>
    <div class="agency-overview-legend" role="group" aria-label="大图指标图例">
      <span v-for="series in displaySeries" :key="series.id" class="legend-item" :data-legend-trend="series.id"
        :title="series.sampleCount === undefined ? undefined : `${series.sampleCount} 个原始样本`">
        <svg viewBox="0 0 20 6" aria-hidden="true" :style="{ color: series.color }">
          <line x1="0" x2="20" y1="3" y2="3" stroke="currentColor" stroke-width="2" :stroke-dasharray="series.dash" />
        </svg>
        {{ series.label }}
        <strong v-if="series.latest">{{ series.format(series.latest.numeric_value) }}</strong>
        <small v-else>{{ series.unavailable ? '平台未提供' : loading ? '读取中' : '暂无样本' }}</small>
      </span>
      <small v-if="reference" class="scale-note">
        左轴 {{ reference.label }}<template v-if="plottedSeries.length > 1"> · 其他指标独立刻度</template>
      </small>
    </div>
    <div v-if="!traces.length && !incidentWindow" class="muted-text">{{ loading ? '加载历史趋势中…' : '暂无可绘制的数值样本' }}</div>
    <div v-else class="agency-overview-frame">
      <TrendYAxis :ticks="yTicks" :top="TOP / HEIGHT * 100" :bottom="BOTTOM / HEIGHT * 100" />
      <div class="trend-svg-wrap agency-overview-plot">
        <span v-if="!traces.length" class="trend-empty-hint">{{ loading ? '加载历史趋势中…' : '暂无可绘制的数值样本' }}</span>
        <svg :viewBox="`0 0 ${WIDTH} ${HEIGHT}`" preserveAspectRatio="none" role="img" aria-label="代理平台多指标历史趋势" @pointermove="trackPointer" @pointerleave="hoverX = null" @click="bands?.pickAt($event)">
          <defs>
            <linearGradient :id="gradientId" x1="0" x2="0" y1="0" y2="1">
              <stop offset="0" stop-color="#7adfff" stop-opacity=".32" />
              <stop offset=".55" stop-color="#50afd8" stop-opacity=".12" />
              <stop offset="1" stop-color="#4c9bbd" stop-opacity=".02" />
            </linearGradient>
          </defs>
          <g class="agency-overview-grid">
            <line v-for="y in [TOP, (TOP + BOTTOM) / 2, BOTTOM]" :key="y" :x1="LEFT" :x2="RIGHT" :y1="y" :y2="y" />
            <line v-for="i in 5" :key="i" :x1="LEFT + (i - 1) * (RIGHT - LEFT) / 4" :x2="LEFT + (i - 1) * (RIGHT - LEFT) / 4" :y1="TOP" :y2="BOTTOM" />
          </g>
          <g v-for="trace in traces" :key="trace.id" :data-overview-trend="trace.id" :style="{ color: trace.color }">
            <path v-if="trace.area" :d="trace.area" :fill="`url(#${gradientId})`" />
            <path v-if="trace.line" class="agency-overview-line" :d="trace.line" :stroke-dasharray="trace.dash" vector-effect="non-scaling-stroke" />
            <circle v-for="(dot, index) in trace.dots" :key="index" class="agency-overview-dot" :cx="dot.x" :cy="dot.y" r="1.7" />
          </g>
          <line v-if="hoverX !== null" :x1="hoverX" :x2="hoverX" :y1="TOP" :y2="BOTTOM" class="agency-overview-cursor" vector-effect="non-scaling-stroke" />
        </svg>
        <ChartIncidentBands v-if="incidentWindow" ref="bands" :timeline="incidentWindow" :series="incidentSeries" @select="emit('select-incident', $event)" />
        <div v-if="hoverSamples.length" class="agency-overview-tooltip" :class="{ 'tooltip-start': (hoverX ?? 0) > WIDTH / 2 }">
          <div v-for="sample in hoverSamples" :key="sample.id">
            <span :style="{ color: sample.color }">{{ sample.label }}</span>
            <strong>{{ sample.value }}</strong>
            <small>{{ sample.time }}</small>
          </div>
        </div>
      </div>
      <div v-if="tickLabels.length" class="agency-overview-ticks" aria-hidden="true">
        <span v-for="tick in tickLabels" :key="tick.ratio" :class="{ 'tick-start': tick.ratio === 0, 'tick-end': tick.ratio === 1 }" :style="{ left: `${tick.ratio * 100}%` }">{{ tick.label }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.trend-empty-hint { position: absolute; inset: 0; display: grid; place-items: center; color: #adc8dc; pointer-events: none; }
.agency-overview { display: flex; flex: 1 0 auto; flex-direction: column; gap: 2px; }
.agency-overview-legend { display: flex; flex-wrap: wrap; align-items: baseline; gap: 5px 14px; color: #afc9da; font-size: 11px; line-height: 1.45; }
.legend-item { display: inline-flex; align-items: center; gap: 5px; }
.legend-item svg { flex: none; width: 14px; height: 5px; }
.legend-item strong { color: #e1f4ff; font-weight: 550; font-variant-numeric: tabular-nums; }
.legend-item small, .scale-note { color: var(--console-muted, #98b4c8); font-size: inherit; }
.scale-note { margin-inline-start: auto; }
.agency-overview-frame {
  display: grid;
  flex: 1 0 auto;
  grid-template-columns: max-content minmax(0, 1fr);
  grid-template-rows: minmax(var(--dashboard-plot-min-height, 125px), 1fr) auto;
}
.agency-overview .muted-text { flex: 1 0 var(--dashboard-plot-min-height, 125px); }
.agency-overview > .muted-text { display: grid; place-items: center; color: var(--console-muted, #adc8dc); background: #0b18245e; border-radius: 6px; }
.agency-overview-plot { grid-area: 1 / 2; position: relative; min-width: 0; height: 100%; }
.agency-overview-plot > svg { display: block; width: 100%; height: 100%; }
.agency-overview-grid { stroke: #284a5c; stroke-width: .7; opacity: .64; }
.agency-overview-grid line { vector-effect: non-scaling-stroke; }
.agency-overview-line { fill: none; stroke: currentColor; stroke-width: 1.65; stroke-linejoin: round; }
.agency-overview-dot { fill: currentColor; }
.agency-overview-cursor { stroke: #b4d9ec; stroke-dasharray: 3 4; opacity: .55; pointer-events: none; }
.agency-overview-tooltip { position: absolute; z-index: 1; inset: auto min(4%, 14px) 16px auto; max-width: 90%; padding: 5px 8px; border: 1px solid #365267; border-radius: 3px; background: #0b1825eb; color: #e1f4ff; font-size: 11px; pointer-events: none; }
.agency-overview-tooltip.tooltip-start { inset-inline: min(4%, 14px) auto; }
.agency-overview-tooltip > div { display: flex; flex-wrap: wrap; gap: 0 7px; }
.agency-overview-tooltip strong { font-variant-numeric: tabular-nums; }
.agency-overview-tooltip small { color: #98b4c8; font-size: inherit; }
.agency-overview-ticks { grid-area: 2 / 2; position: relative; margin: -9px 2.94118% 0; min-height: 1.4em; color: #a9c6da; font-size: 11px; }
.agency-overview-ticks span { position: absolute; transform: translateX(-50%); white-space: nowrap; }
.agency-overview-ticks .tick-start { transform: none; }
.agency-overview-ticks .tick-end { transform: translateX(-100%); }
</style>
