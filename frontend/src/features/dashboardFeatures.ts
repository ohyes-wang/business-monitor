import { defineAsyncComponent, type Component } from "vue";
import type { ModuleSnapshot } from "../types/contract";
import { legacyPriceAction, supportsPricing } from "./pricing/capability";

export interface DashboardFeature {
  id: string;
  label: string;
  overview: Component;
  module?: {
    panel: Component;
    entry: Component;
    supports: (module: ModuleSnapshot) => boolean;
    ownsAction?: (id: string) => boolean;
  };
}

export const dashboardFeatures: readonly DashboardFeature[] = [
  {
    id: "pricing",
    label: "价格总览",
    overview: defineAsyncComponent(() => import("./pricing/PriceOverviewDialog.vue")),
    module: {
      panel: defineAsyncComponent(() => import("./pricing/PriceCatalogDialog.vue")),
      entry: defineAsyncComponent(() => import("./pricing/PriceModuleEntry.vue")),
      supports: supportsPricing,
      ownsAction: legacyPriceAction,
    },
  },
];
