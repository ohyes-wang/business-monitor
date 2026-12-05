import type { MetricItem, ModuleSnapshot, ModuleStatus } from "../types/contract";

export const financeFields = [
  { key: "finance_gateway_balance", label: "网关余额" },
  { key: "finance_recharge_today", label: "今日充值", period: "finance_recharge_today_period", periodLength: 10 },
  { key: "finance_recharge_month", label: "本月充值", period: "finance_recharge_month_period", periodLength: 7 },
] as const;

const beijingOffsetMs = 8 * 60 * 60 * 1000;
const dayMs = 24 * 60 * 60 * 1000;

const statusLabels: Record<ModuleStatus, string> = {
  ok: "正常",
  warn: "部分数据不可用",
  error: "采集失败",
  auth_expired: "凭证失效",
  stale: "数据陈旧",
};

export function financeCalendar(now: number) {
  const businessTime = now + beijingOffsetMs;
  return {
    date: new Date(businessTime).toISOString().slice(0, 10),
    nextDayInMs: dayMs - businessTime % dayMs,
  };
}

export function isPlatformFinanceModule(module: ModuleSnapshot): boolean {
  return module.category === "custom" && (
    module.actions.some(({ id }) => id === "update_monitor_key") ||
    financeFields.every(({ key }) => module.detail.metrics.some((metric) => metric.key === key))
  );
}

export function financeStatusLabel(module: ModuleSnapshot): string {
  if (module.detail.collection?.in_progress) return "采集中";
  if (module.summary.badge_value === "待配置") return "待配置";
  return statusLabels[module.status];
}

export function readPlatformFinanceMetrics(module: ModuleSnapshot, date: string): MetricItem[] {
  const metrics = new Map(module.detail.metrics.map((metric) => [metric.key, metric]));
  const hasCurrentResult = module.status === "ok" || module.status === "warn";
  return financeFields.map((field) => {
    const metric = metrics.get(field.key);
    const periodMatches = !("period" in field) || metrics.get(field.period)?.value === date.slice(0, field.periodLength);
    if (!metric || !periodMatches) {
      return { key: field.key, label: field.label, value: "—", numeric_value: null, unit: null, status: "stale" };
    }
    if (!hasCurrentResult && metric.status === "ok") return { ...metric, status: "stale", numeric_value: null };
    return metric;
  });
}

export function isLastValidFinanceMetric(metric: MetricItem): boolean {
  return metric.status === "stale" && metric.value !== "—";
}

function isCurrentAmount(metric: MetricItem): boolean {
  return metric.status === "ok" && metric.numeric_value != null && Number.isFinite(metric.numeric_value);
}

export function financeComplete(module: ModuleSnapshot, date: string): boolean {
  return readPlatformFinanceMetrics(module, date).every(isCurrentAmount);
}

export function financePartialReason(module: ModuleSnapshot, amounts: MetricItem[]): string {
  if (module.status !== "warn") return "";
  const missing = amounts.filter((metric) => !isCurrentAmount(metric));
  if (!missing.length) return "";
  if (missing.length === 1 && missing[0].key === "finance_gateway_balance") {
    return isLastValidFinanceMetric(missing[0]) ? "余额暂用上次有效值，充值已更新" : "余额暂不可用，充值已更新";
  }
  return missing.map((m) => m.label + (isLastValidFinanceMetric(m) ? "暂用上次有效值" : "暂不可用")).join("，");
}
