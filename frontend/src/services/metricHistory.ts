import type { HistoryPoint, ModuleSnapshot } from "../types/contract";

export const historyPeriods = [
  { hours: 24, label: "24 小时" },
  { hours: 168, label: "7 天" },
  { hours: 720, label: "30 天" },
] as const;

export type HistoryHours = typeof historyPeriods[number]["hours"];
export type HistoryMode = "raw" | "daily";
export type CounterPolicy = "cumulative" | "monthly" | "monthly-net";

export function getDailyCounterPolicy(module: ModuleSnapshot | null | undefined, metricKey: string): CounterPolicy | undefined {
  return module?.detail.metrics.find((item) => item.key === metricKey)?.counter_policy ?? undefined;
}

export function localCalendarDay(recordedAt: number): number {
  const date = new Date(recordedAt * 1000);
  return Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86_400_000;
}

function localMonth(recordedAt: number): number {
  const date = new Date(recordedAt * 1000);
  return date.getFullYear() * 12 + date.getMonth();
}

type NumericSample = HistoryPoint & { numeric_value: number };

function sampleHistoryForPlot(points: NumericSample[], limit: number): NumericSample[] {
  if (points.length <= limit) return points;
  const last = points.length - 1;
  const buckets = Math.floor((limit - 2) / 2);
  if (!buckets) return [points[0], points[last]];
  const bucketSize = Math.ceil((last - 1) / buckets);
  const sampled = [points[0]];
  // 长周期压缩绘制点数，各区间仍保留峰值和谷值。
  for (let i = 1; i < last; i += bucketSize) {
    let min = i;
    let max = i;
    for (let j = i + 1; j < Math.min(i + bucketSize, last); j += 1) {
      if (points[j].numeric_value < points[min].numeric_value) min = j;
      if (points[j].numeric_value > points[max].numeric_value) max = j;
    }
    sampled.push(points[Math.min(min, max)]);
    if (min !== max) sampled.push(points[Math.max(min, max)]);
  }
  sampled.push(points[last]);
  return sampled;
}

export function splitHistoryRuns(
  points: HistoryPoint[],
  { pollIntervalSec, sampled, daily, gapStarts = [] }: {
    pollIntervalSec?: number; sampled: boolean; daily: boolean; gapStarts?: number[];
  },
): NumericSample[][] {
  let threshold = Infinity;
  if (!sampled && !daily) {
    let interval = pollIntervalSec;
    if (interval === undefined || !Number.isFinite(interval) || interval <= 0) {
      const intervals = points.slice(1).map((point, index) => point.recorded_at - points[index].recorded_at)
        .filter((gap) => gap > 0 && gap <= 900).sort((left, right) => left - right);
      interval = intervals.length >= 3 ? intervals[Math.floor(intervals.length / 2)] : 300;
    }
    threshold = Math.max(900, 4 * interval);
  }
  const runs: NumericSample[][] = [];
  let current: NumericSample[] = [];
  let gapIndex = 0;
  for (const point of points) {
    const time = point.recorded_at;
    if (!Number.isFinite(time)) continue;
    if (point.numeric_value == null || !Number.isFinite(point.numeric_value)) {
      current = [];
      continue;
    }
    const previous = current[current.length - 1];
    if (previous) {
      while (gapIndex < gapStarts.length && gapStarts[gapIndex] <= previous.recorded_at) gapIndex++;
      const gap = time - previous.recorded_at > threshold || gapStarts[gapIndex] <= time ||
        (daily && localCalendarDay(time) - localCalendarDay(previous.recorded_at) > 1);
      if (gap) current = [];
    }
    if (point.break_before) current = [];
    if (!current.length) runs.push(current);
    current.push(point as NumericSample);
  }
  return runs;
}

export function sampleHistoryRuns(runs: NumericSample[][], limit = 320): NumericSample[][] {
  const total = runs.reduce((sum, run) => sum + run.length, 0);
  if (total <= limit) return runs;
  const required = runs.reduce((sum, run) => sum + Math.min(run.length, 2), 0);
  if (total === required) return runs;
  const budget = Math.max(0, limit - required);
  let excess = 0;
  let allocated = 0;
  return runs.map((run) => {
    const endpoints = Math.min(run.length, 2);
    excess += run.length - endpoints;
    const share = Math.floor(excess * budget / (total - required));
    const result = sampleHistoryForPlot(run, endpoints + share - allocated);
    allocated = share;
    return result;
  });
}

export function calculateDailyNet(points: HistoryPoint[], policy: CounterPolicy): HistoryPoint[] {
  const ordered = points
    .filter((p): p is NumericSample =>
      (p.status === "ok" || p.status === "warn") && p.numeric_value !== null && Number.isFinite(p.numeric_value)
    )
    .sort((a, b) => a.recorded_at - b.recorded_at);
  const days = new Map<number, NumericSample[]>();
  for (const sample of ordered) {
    const day = localCalendarDay(sample.recorded_at);
    const bucket = days.get(day);
    if (bucket) bucket.push(sample);
    else days.set(day, [sample]);
  }

  return [...days].map(([day, samples]) => {
    const first = samples[0];
    const last = samples[samples.length - 1];
    const previousDay = days.get(day - 1);
    const previous = previousDay?.[previousDay.length - 1];
    const baseline = previous && (policy === "cumulative" || localMonth(previous.recorded_at) === localMonth(first.recorded_at))
      ? previous
      : first;
    let priorValue = baseline.numeric_value;
    let reset = false;
    for (const sample of samples) {
      const nextValue = sample.numeric_value;
      if (policy === "monthly-net" ? priorValue > 0 && nextValue === 0 : nextValue < priorValue) {
        reset = true;
        break;
      }
      priorValue = nextValue;
    }
    const difference = last.numeric_value - baseline.numeric_value;
    const observed = last.recorded_at > baseline.recorded_at && !reset && Number.isFinite(difference);
    return {
      recorded_at: last.recorded_at,
      numeric_value: observed ? Number(difference.toFixed(6)) : null,
      status: observed ? last.status : "stale",
    };
  });
}
