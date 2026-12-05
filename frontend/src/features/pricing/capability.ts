import type { ModuleSnapshot } from "../../types/contract";

export function legacyPriceAction(id: string): boolean {
  return id.endsWith("_price_catalog");
}

export function supportsPricing(module: ModuleSnapshot): boolean {
  return module.detail.features?.includes("pricing") ?? module.actions.some(({ id }) => legacyPriceAction(id));
}
