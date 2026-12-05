import { ref, shallowRef } from "vue";
import type { HistoryPoint, ModuleSnapshot } from "../types/contract";
import { fetchModuleHistory } from "./client";

const hours = 24;
const windowStart = () => Math.floor(Date.now() / 1000) - hours * 3600;

function trim(points: HistoryPoint[], since: number) {
  let first = 0;
  while (first < points.length && points[first].recorded_at < since) first++;
  return first ? points.slice(first) : points;
}

function upsert(points: HistoryPoint[], sample: HistoryPoint) {
  const last = points[points.length - 1];
  if (!last || last.recorded_at < sample.recorded_at) return [...points, sample];
  const index = points.findIndex(p => p.recorded_at >= sample.recorded_at);
  const previous = points[index];
  const sameTime = sample.recorded_at === previous.recorded_at;
  if (sameTime && previous.numeric_value === sample.numeric_value && previous.status === sample.status) return points;
  return [...points.slice(0, index), sample, ...points.slice(sameTime ? index + 1 : index)];
}

export function useSelectedHistory() {
  const points = shallowRef<HistoryPoint[]>([]);
  const loading = ref(false);
  let selection: { moduleId: string; key: string } | undefined;
  let request: { controller: AbortController; received: HistoryPoint[] } | undefined;
  let loaded = false;
  let lastCollection: string | undefined;
  let lastTime: number | undefined;

  function clear() {
    request?.controller.abort();
    request = undefined;
    selection = undefined;
    lastCollection = undefined;
    lastTime = undefined;
    loaded = false;
    loading.value = false;
    points.value = [];
  }

  async function reload() {
    if (!selection) return;
    request?.controller.abort();
    const current = { controller: new AbortController(), received: [] as HistoryPoint[] };
    request = current;
    loading.value = true;
    loaded = false;
    lastTime = Math.floor(Date.now() / 1000);
    try {
      const { points: stored } = await fetchModuleHistory(selection.moduleId, selection.key, hours, current.controller.signal);
      if (request !== current) return;
      const cutoff = windowStart();
      // SQL orders by timestamp. Multiple manual collections can finish in the same second.
      let merged = stored.filter((point, index) =>
        point.recorded_at >= cutoff && point.recorded_at !== stored[index + 1]?.recorded_at);
      // The SQL query may have finished before the next committed collection arrived on the socket.
      for (const point of current.received) {
        if (point.recorded_at >= cutoff) merged = upsert(merged, point);
      }
      points.value = merged;
      loaded = true;
    } catch {
      // Keep the last usable curve. The next collection retries a failed baseline.
    } finally {
      if (request === current) {
        request = undefined;
        loading.value = false;
      }
    }
  }

  function select(moduleId: string, key: string) {
    if (selection?.moduleId !== moduleId || selection.key !== key) {
      clear();
      selection = { moduleId, key };
    }
    if (!loaded && !request) return reload();
  }

  function observe(module: ModuleSnapshot, collectionId?: string) {
    if (selection?.moduleId !== module.module_id || !collectionId || collectionId === lastCollection) return;
    lastCollection = collectionId;
    const info = module.detail.collection;
    if (info?.in_progress || info?.restored) return;
    const previousTime = lastTime;
    lastTime = module.updated_at;
    const cutoff = windowStart();
    let next = trim(points.value, cutoff);
    const pollFailure = module.summary.alert_fingerprint === "poll_timeout" || module.summary.alert_fingerprint === "poll_exception";
    // A plugin may return ERROR with good numbers from independent checks. The scheduler
    // skips metrics only when a poll throws or auth is suspended; a null value has no SQL row.
    const metric = module.detail.metrics.find(item => item.key === selection?.key);
    if (!info?.persistence_error && !pollFailure && !info?.paused && module.status !== "auth_expired" &&
        metric?.numeric_value != null && Number.isFinite(metric.numeric_value) && lastTime >= cutoff) {
      const sample: HistoryPoint = { recorded_at: lastTime, numeric_value: metric.numeric_value, status: metric.status };
      next = upsert(next, sample);
      request?.received.push(sample);
    }
    points.value = next;
    // A write may have failed before or after committing the metrics. Query the persisted result.
    const gap = previousTime !== undefined && module.poll_interval_sec > 0 &&
      lastTime - previousTime > 2 * module.poll_interval_sec;
    if (info?.persistence_error || gap || (!loaded && !request)) return reload();
  }

  return { points, loading, select, observe, reload, clear };
}
