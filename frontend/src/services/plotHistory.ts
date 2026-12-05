import { ref, shallowReactive, watch, type Ref } from "vue";
import { fetchModuleHistory } from "./client";
import type { CounterPolicy, HistoryHours } from "./metricHistory";
import type { HistoryPoint } from "../types/contract";

export interface PlotQuery {
  moduleId: string;
  keys: string[];
  hours: HistoryHours;
  limit: number;
  policy?: CounterPolicy;
}

type PlotRevision = string | number;

interface PlotEntry {
  revision: PlotRevision;
  limit: number;
  points: HistoryPoint[];
  count?: number;
}

export function usePlotPrecision(element: Ref<HTMLElement | null>, visible: Ref<boolean> = ref(true)) {
  const limit = ref(0);
  watch([element, visible], ([target, active], _, onCleanup) => {
    limit.value = 0;
    if (!target || !active) return;
    let settle: number | undefined;
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width <= 0) return;
      const next = Math.max(128, Math.min(2048, Math.ceil(entry.contentRect.width / 64) * 64));
      window.clearTimeout(settle);
      if (!limit.value) limit.value = next;
      else if (next !== limit.value) settle = window.setTimeout(() => { limit.value = next; }, 120);
    });
    observer.observe(target);
    onCleanup(() => {
      observer.disconnect();
      window.clearTimeout(settle);
    });
  }, { flush: "post" });
  return limit;
}

export function usePlotHistory() {
  const cache = shallowReactive(new Map<string, PlotEntry>());
  const pending = shallowReactive(new Map<string, { revision: PlotRevision; limit: number; controller: AbortController }>());
  const keyOf = (q: PlotQuery) => JSON.stringify([
    q.moduleId, q.keys.length > 1 ? [...new Set(q.keys)].sort() : q.keys, q.hours, q.policy ?? "raw",
  ]);

  async function load(key: string, query: PlotQuery, revision: PlotRevision) {
    const controller = new AbortController();
    pending.set(key, { revision, limit: query.limit, controller });
    try {
      const response = await fetchModuleHistory(query.moduleId, query.keys[0], query.hours, controller.signal, {
        limit: query.limit, sumKeys: query.keys.slice(1), policy: query.policy,
      });
      if (controller.signal.aborted) return;
      cache.delete(key);
      cache.set(key, { revision, limit: query.limit, points: response.points, count: response.sample_count });
      if (cache.size > 48) cache.delete(cache.keys().next().value!);
    } catch {
      // 保留最近一次成功的点集，下次同步可重试。
    } finally {
      if (pending.get(key)?.controller === controller) pending.delete(key);
    }
  }

  async function sync(queries: PlotQuery[], revision: PlotRevision) {
    // 在发请求之前选定同一曲线的最高可见精度，两张图直接使用同一份含断点的点集。
    const visible = new Map<string, PlotQuery>();
    for (const query of queries) {
      const key = keyOf(query);
      if (query.limit > (visible.get(key)?.limit ?? 0)) visible.set(key, query);
    }
    for (const [key, request] of pending) {
      const query = visible.get(key);
      if (!query || request.revision !== revision || request.limit < query.limit) {
        request.controller.abort();
        pending.delete(key);
      }
    }
    const loads = [];
    for (const [key, query] of visible) {
      const saved = cache.get(key);
      if (pending.has(key) || (saved?.revision === revision && saved.limit >= query.limit)) continue;
      loads.push(load(key, query, revision));
    }
    await Promise.all(loads);
  }

  function read(query: PlotQuery) {
    const key = keyOf(query);
    const saved = cache.get(key);
    const loading = pending.has(key);
    if (saved || loading) return { points: saved?.points ?? [], count: saved?.count, loading };
  }

  function clear() {
    for (const request of pending.values()) request.controller.abort();
    pending.clear();
    cache.clear();
  }
  return { sync, read, clear };
}
