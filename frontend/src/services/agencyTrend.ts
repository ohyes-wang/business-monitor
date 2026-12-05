import type { HistoryPoint, MetricItem, ModuleSnapshot } from "../types/contract";

export const agencyTrendOptions = [
  { id: "registrations", label: "本月新增用户", shortLabel: "本月新增", description: "本月会员注册量或新增用户数", color: "#77e2b2", dash: "3 2" },
  { id: "volume", label: "今日业务量", shortLabel: "今日业务量", description: "今日销量或今日开通线路数", color: "#ffd082", dash: "6 2" },
  { id: "earnings", label: "本月收益", shortLabel: "本月收益", description: "平台提供的本月佣金或收益", color: "#c8aeff", dash: "2 2" },
  { id: "expiring", label: "即将到期", shortLabel: "即将到期", description: "按各站提供的三日或七日到期口径", color: "#f8a881", dash: "6 2 1 2" },
  { id: "followups", label: "急需回访", shortLabel: "急需回访", description: "平台标记的急需回访用户数", color: "#f899c6", dash: "4 2 1 2" },
] as const;

export const agencyBalanceTrend = { id: "balance", label: "余额", shortLabel: "余额", color: "#75daff", dash: undefined } as const;

export type AgencyTrendChoice = typeof agencyTrendOptions[number]["id"];
type TrendStyle = typeof agencyBalanceTrend | typeof agencyTrendOptions[number];

export interface AgencyTrendSeries {
  style: TrendStyle;
  keys: string[];
  label: string;
  unit: string;
}

export type NumericHistoryPoint = HistoryPoint & { numeric_value: number };
const preferenceKey = "jkxt:agency-trend-overlays:v1";

const currencyUnits = new Set(["cny", "人民币", "元", "¥", "￥"]);
const expiryKeys = ["sk5_expire_instance_count", "l2tp_expire_instance_count", "android_expire_instance_count"];
const directKeys: Record<Exclude<AgencyTrendChoice, "expiring">, string[]> = {
  registrations: ["month_recommend_user_count", "new_users_month", "month_userRegisterCount"],
  volume: ["today_total_sales", "today_buy_product_count"],
  earnings: ["commission_month", "month_revenue"],
  followups: ["urgent_followups", "wages_visitCount"],
};
const defaultUnits: Record<string, string> = {
  money: "金币", month_userRegisterCount: "人", wages_visitCount: "人",
  today_threeExpiredCount: "个", month_threeExpiredCount: "个",
};

function normalizeAgencyTrendChoices(choices: readonly string[]): AgencyTrendChoice[] {
  return agencyTrendOptions.filter(({ id }) => choices.includes(id)).map(({ id }) => id);
}

export function readAgencyTrendChoices(): AgencyTrendChoice[] {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(preferenceKey) ?? "[]");
    return normalizeAgencyTrendChoices(Array.isArray(saved) ? saved : []);
  } catch {
    return [];
  }
}

export function saveAgencyTrendChoices(choices: string[]): AgencyTrendChoice[] {
  const clean = normalizeAgencyTrendChoices(choices);
  try {
    localStorage.setItem(preferenceKey, JSON.stringify(clean));
  } catch {
    // 当前窗口仍可使用所选指标。
  }
  return clean;
}

export function agencyTotalPoints(module: ModuleSnapshot): MetricItem | undefined {
  if (module.category !== "agency") return;
  return module.detail.metrics.find(({ key, unit }) => key === "total_score" && unit?.trim() === "积分");
}

export function getAgencyTrendSeries(module: ModuleSnapshot, choices: readonly string[]): AgencyTrendSeries[] {
  const metrics = new Map(module.detail.metrics.map((metric) => [metric.key, metric]));
  const first = (keys: string[]) => keys.map((key) => metrics.get(key)).find((metric) => metric !== undefined);
  const result: AgencyTrendSeries[] = [];
  const addMetric = (style: TrendStyle, metric: MetricItem | undefined) => {
    if (!metric) return;
    const unit = metric.unit || defaultUnits[metric.key] || "";
    result.push({ style, keys: [metric.key], label: metric.label, unit: currencyUnits.has(unit.toLowerCase()) ? "元" : unit });
  };
  const declarations = module.detail.trend_series;
  if (declarations != null) {
    for (const style of [agencyBalanceTrend, ...agencyTrendOptions]) {
      if (style.id !== "balance" && !choices.includes(style.id)) continue;
      const selection = declarations[style.id];
      if (selection === undefined) continue;
      const keys = typeof selection === "string" ? [selection] : selection;
      const knownUnits = new Set(keys.flatMap((key) => {
        const metric = metrics.get(key);
        if (!metric) return [];
        const unit = metric.unit?.trim() ?? "";
        return [currencyUnits.has(unit.toLowerCase()) ? "元" : unit];
      }));
      if (knownUnits.size > 1) continue;
      result.push({
        style, keys, label: (keys.length === 1 && metrics.get(keys[0])?.label) || style.label,
        unit: knownUnits.values().next().value ?? "",
      });
    }
    return result;
  }

  const score = metrics.get("score");
  const cashScore = score?.unit && currencyUnits.has(score.unit.trim().toLowerCase()) ? score : undefined;
  addMetric(agencyBalanceTrend, first(["withdrawable_wage", "commission_available"]) ?? cashScore ??
    agencyTotalPoints(module) ?? first(["balance", "coin_balance", "money"]));

  for (const style of agencyTrendOptions) {
    if (!choices.includes(style.id)) continue;
    if (style.id !== "expiring") {
      addMetric(style, first(directKeys[style.id]));
      continue;
    }
    if (expiryKeys.every((key) => metrics.has(key))) {
      result.push({ style, keys: expiryKeys, label: "7 天内到期线路", unit: "条" });
    } else {
      addMetric(style, first(["account_expiring_7d", "today_threeExpiredCount", "month_threeExpiredCount"]));
    }
  }
  return result;
}

export function isAgencyTrendSample(point: HistoryPoint | undefined): point is NumericHistoryPoint {
  return !!point && (point.status === "ok" || point.status === "warn") && point.numeric_value !== null &&
    Number.isFinite(point.numeric_value) && Number.isFinite(point.recorded_at);
}

export function agencyTrendHistory(series: AgencyTrendSeries, read: (key: string) => HistoryPoint[]): HistoryPoint[] {
  const sources = series.keys.map(read);
  if (sources.length === 1) {
    return sources[0].map((point) => isAgencyTrendSample(point) ? point : { ...point, numeric_value: null });
  }
  const byTime = sources.map((points) => new Map(points.map((point) => [point.recorded_at, point])));
  const timestamps = new Set(sources.flatMap((points) => points.map((point) => point.recorded_at)));
  return [...timestamps].sort((a, b) => a - b).map((recorded_at) => {
    const matches = byTime.map((points) => points.get(recorded_at));
    const total = matches.every(isAgencyTrendSample) ? matches.reduce((sum, point) => sum + point.numeric_value, 0) : null;
    const valid = total !== null && Number.isFinite(total);
    return { recorded_at, numeric_value: valid ? total : null, status: valid ? "ok" : "stale" };
  });
}
