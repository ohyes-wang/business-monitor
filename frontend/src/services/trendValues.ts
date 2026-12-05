import { financeFields } from "./platformFinance";

const integerUnits = new Set(["人", "单", "个", "件", "台", "次", "条", "笔", "户", "张", "节点", "订单", "工单"]);
const yuanUnits = new Set(["cny", "rmb", "人民币", "元", "¥", "￥"]);
const financeKeys = new Set<string>(financeFields.map(({ key }) => key));
const standard = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const integer = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 });
const decimal = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const latency = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 });

export function trendValueFormatter(key: string, unit?: string | null, daily = false): (value: number) => string {
  const symbol = unit?.trim() || (
    /^(cpu|memory|disk)$|_(?:pct|percent)$/i.test(key) ? "%"
    : /_ms$|^proxy_latency$/i.test(key) ? "ms"
    : ""
  );
  const normalizedUnit = symbol.toLowerCase();
  const currency = yuanUnits.has(normalizedUnit);
  const formatter = currency || financeKeys.has(key) ? decimal
    : symbol === "%" ? percent
    : normalizedUnit === "ms" ? latency
    : integerUnits.has(symbol) || (!symbol && /(?:^|_)(?:count|orders|tickets)(?:_|$)/i.test(key)) ? integer
    : standard;
  const suffix = currency || !symbol ? "" : symbol === "%" ? "%" : ` ${symbol}`;
  return (value) => {
    if (!Number.isFinite(value)) return "—";
    const amount = formatter.format(Math.abs(value));
    const sign = Number(amount.replace(/[,.]/g, "")) === 0 ? "" : value < 0 ? "-" : daily ? "+" : "";
    return `${sign}${currency ? "¥" : ""}${amount}${suffix}`;
  };
}

export interface TrendTick {
  ratio: number;
  label: string;
}

export function trendAxisTicks(low: number, high: number, format: (value: number) => string): TrendTick[] {
  if (!Number.isFinite(low) || !Number.isFinite(high)) return [];
  const ratios = [0, .5, 1];
  const ticks = ratios.map((ratio) => ({ ratio, label: format(high * (1 - ratio) + low * ratio) }));
  if (ticks.every(({ label }) => label === ticks[1].label)) return [ticks[1]];
  return ticks.filter((tick, index) => index === 0 || tick.label !== ticks[index - 1].label);
}
