import { shallowRef } from "vue";
import type { GlobalStats, ModuleSnapshot } from "../types/contract";
import { isPlatformFinanceModule, readPlatformFinanceMetrics } from "./platformFinance";

export type CollectionFeedbackMap = Record<string, { id: string; amounts: string[] } | undefined>;

// Only completed polls carry an ID. Actions, stale transitions and initial snapshots do not.
export function useCollectionFeedback() {
  const active = shallowRef<CollectionFeedbackMap>({});
  const lastIds = new Map<string, bigint>();
  const timers = new Map<string, number>();

  function reset() {
    timers.forEach((timer) => window.clearTimeout(timer));
    timers.clear();
    lastIds.clear();
    active.value = {};
  }

  function record(id: string, previous: ModuleSnapshot | undefined, current: ModuleSnapshot, date: string,
                  oldStats: GlobalStats, newStats: GlobalStats) {
    const key = current.module_id;
    if (!/^\d+$/.test(id)) return false;
    const sequence = BigInt(id);
    const last = lastIds.get(key);
    if (last !== undefined && last >= sequence) return false;
    const baseline = previous?.detail.collection?.collection_id;
    if (baseline && /^\d+$/.test(baseline) && BigInt(baseline) >= sequence) return false;
    lastIds.set(key, sequence);
    if (document.hidden) return true;
    const amounts: string[] = [];
    if (previous?.category === "agency" && ["ok", "warn"].includes(previous.status) && ["ok", "warn"].includes(current.status)) {
      for (const field of ["cny_withdrawable_total", "coin_balance_total"] as const) {
        if (field === "cny_withdrawable_total" && (!newStats.cny_withdrawable_source_count ||
          oldStats.cny_withdrawable_source_count !== newStats.cny_withdrawable_source_count)) continue;
        if (Number.isFinite(oldStats[field]) && Number.isFinite(newStats[field]) && oldStats[field] !== newStats[field]) amounts.push(field);
      }
    }
    if (previous && isPlatformFinanceModule(current)) {
      const before = readPlatformFinanceMetrics(previous, date);
      for (const [i, m] of readPlatformFinanceMetrics(current, date).entries()) {
        const old = before[i];
        if (m.status !== "ok" || m.numeric_value == null || old.value === "—") continue;
        const n = old.numeric_value ?? Number(old.value.replace(/,/g, ""));
        if (Number.isFinite(n) && n !== m.numeric_value) amounts.push(m.key);
      }
    }
    active.value = { ...active.value, [key]: { id, amounts } };
    window.clearTimeout(timers.get(key));
    timers.set(key, window.setTimeout(() => {
      const next = { ...active.value };
      delete next[key];
      active.value = next;
      timers.delete(key);
    }, 1100));
    return true;
  }

  return { active, reset, record };
}
