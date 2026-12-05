export type PriceRole = "cost" | "original" | "quote";

export type PriceChangeKind =
  | "price_changed" | "price_missing" | "price_available"
  | "plan_added" | "plan_missing" | "plan_changed" | "period_added" | "period_missing";

export interface PriceHistoryChange {
  kind: PriceChangeKind;
  product_id: string;
  product_label: string;
  plan_id?: string | null;
  plan_name: string;
  period: string | null;
  price_role: PriceRole | null;
  before: string | null;
  after: string | null;
  requires_review: boolean;
}

export interface PriceHistoryRecord {
  id: number;
  collected_at: number;
  has_previous: boolean;
  unavailable_group_ids: string[];
  changes: PriceHistoryChange[];
}

export interface PriceHistoryPage {
  records: PriceHistoryRecord[];
  next_before_id: number | null;
}

export type PriceOverviewCategory = "SK5" | "L2TP" | "other";

export interface PriceOverviewChange extends PriceHistoryChange {
  collected_at: number;
}

export interface PriceOverviewPeriod {
  key: string;
  label: string;
  prices: Partial<Record<PriceRole, { value: string | null; last_change: PriceOverviewChange | null }>>;
}

export interface PriceOverviewPlan {
  id: string | null;
  key: string;
  name: string;
  series: string | null;
  comparison_key: string | null;
  category: PriceOverviewCategory;
  periods: PriceOverviewPeriod[];
}

export interface PriceRoleDisplay {
  key: PriceRole;
  label: string;
  unit: string | null;
}

export interface PriceOverviewGroup {
  id: string;
  label: string;
  category: PriceOverviewCategory;
  status: "current" | "previous_valid" | "unavailable";
  collected_at: number | null;
  last_change: PriceOverviewChange | null;
  rate?: string | null;
  roles: PriceRoleDisplay[];
  plans: PriceOverviewPlan[];
}

export interface PriceSnapshot {
  collected_at: number | null;
  last_change: PriceOverviewChange | null;
  groups: PriceOverviewGroup[];
}

export interface PriceOverviewModule extends PriceSnapshot {
  read_status?: "saved" | "empty" | "read_error";
  module_id: string;
  name: string;
  source: string;
}

export interface PriceOverview {
  modules: PriceOverviewModule[];
}

export interface PriceCatalog {
  module_id: string;
  name: string;
  source: string;
  baseline: { captured_on: string; groups: PriceOverviewGroup[] } | null;
  latest: PriceSnapshot;
  promotion_name: string | null;
}
