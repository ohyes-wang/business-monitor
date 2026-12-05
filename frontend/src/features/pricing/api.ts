import { shallowReactive } from "vue";
import { apiFetch } from "../../services/client";
import type { PriceCatalog, PriceHistoryPage, PriceOverview } from "./types";

const savedCatalogs = shallowReactive(new Map<string, boolean>());

export function hasSavedPriceCatalog(moduleId: string): boolean | undefined {
  return savedCatalogs.get(moduleId);
}

export async function fetchPriceCatalog(moduleId: string, signal: AbortSignal, collect = false): Promise<PriceCatalog> {
  const catalog = await apiFetch<PriceCatalog>(`/api/v1/modules/${encodeURIComponent(moduleId)}/price-catalog`, {
    signal,
    method: collect ? "POST" : "GET",
  });
  if (!signal.aborted && (catalog.latest.collected_at !== null || !savedCatalogs.get(moduleId))) {
    savedCatalogs.set(moduleId, catalog.latest.collected_at !== null);
  }
  return catalog;
}

export function fetchPriceHistory(
  moduleId: string, changedOnly: boolean, beforeId: number | null, signal: AbortSignal,
): Promise<PriceHistoryPage> {
  const query = new URLSearchParams({ limit: "20", changed_only: String(changedOnly) });
  if (beforeId !== null) query.set("before_id", String(beforeId));
  return apiFetch(`/api/v1/modules/${encodeURIComponent(moduleId)}/price-history?${query}`, { signal });
}

export function fetchPriceOverview(signal: AbortSignal): Promise<PriceOverview> {
  return apiFetch("/api/v1/price-overview", { signal });
}
