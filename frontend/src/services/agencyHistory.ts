import { shallowReactive } from "vue";
import type { HistoryPoint, ModuleSnapshot } from "../types/contract";
import { fetchModuleHistory } from "./client";
import type { HistoryHours } from "./metricHistory";

const empty: HistoryPoint[] = [];

interface HistoryEntry {
  points: HistoryPoint[];
  state: "needed" | "loading" | "loaded";
}

function slot(moduleId: string, key: string): string {
  return `${moduleId}:${key}`;
}

function mergePoints(points: HistoryPoint[], incoming: HistoryPoint[], hours: HistoryHours): HistoryPoint[] {
  const cutoff = Math.floor(Date.now() / 1000) - hours * 3600;
  const samples = new Map<number, HistoryPoint>();
  for (const point of [...points, ...incoming]) {
    if (point.recorded_at >= cutoff && Number.isFinite(point.recorded_at)) samples.set(point.recorded_at, point);
  }
  return [...samples.values()].sort((a, b) => a.recorded_at - b.recorded_at);
}

export function useAgencyHistory() {
  const entries = shallowReactive(new Map<string, HistoryEntry>());
  let controller = new AbortController();

  async function load(moduleId: string, key: string, hours: HistoryHours) {
    const id = slot(moduleId, key);
    entries.set(id, { points: entries.get(id)?.points ?? empty, state: "loading" });
    const { signal } = controller;
    try {
      const { points } = await fetchModuleHistory(moduleId, key, hours, signal);
      if (!signal.aborted) {
        entries.set(id, { points: mergePoints(points, entries.get(id)?.points ?? empty, hours), state: "loaded" });
      }
    } catch {
      if (!signal.aborted) entries.set(id, { points: entries.get(id)?.points ?? empty, state: "needed" });
    }
  }

  function sync(module: ModuleSnapshot, keys: Iterable<string>, hours: HistoryHours) {
    for (const key of keys) {
      const entry = entries.get(slot(module.module_id, key));
      if (!entry || entry.state === "needed") void load(module.module_id, key, hours);
    }
    if ((module.status !== "ok" && module.status !== "warn") || !module.updated_at) return;
    for (const metric of module.detail.metrics) {
      const id = slot(module.module_id, metric.key);
      const cached = entries.get(id);
      if (!cached) continue;
      const value = metric.numeric_value;
      const sample = { recorded_at: module.updated_at, numeric_value: value, status: metric.status };
      const last = cached.points[cached.points.length - 1];
      if (last?.recorded_at === sample.recorded_at && last.numeric_value === value && last.status === sample.status) continue;
      entries.set(id, { ...cached, points: mergePoints(cached.points, [sample], hours) });
    }
  }

  function clear() {
    controller.abort();
    controller = new AbortController();
    entries.clear();
  }

  return {
    sync,
    clear,
    invalidate() {
      controller.abort();
      controller = new AbortController();
      for (const [id, entry] of entries) entries.set(id, { ...entry, state: "needed" });
    },
    read: (moduleId: string, key: string) => entries.get(slot(moduleId, key))?.points ?? empty,
    loading: (moduleId: string, key: string) => entries.get(slot(moduleId, key))?.state === "loading",
  };
}
