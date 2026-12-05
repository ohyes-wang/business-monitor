import type { AgencyTrendRole, MetricItem, ModuleAction, ModuleSnapshot, ModuleStatus } from "../types/contract";
import { agencyTotalPoints, getAgencyTrendSeries } from "./agencyTrend";
import { financeFields, isPlatformFinanceModule, readPlatformFinanceMetrics } from "./platformFinance";
import { statusLabels } from "./statusLabels";
import { trendValueFormatter } from "./trendValues";

interface DrawerKpi {
  key: string;
  label: string;
  value: string;
  status: ModuleStatus;
  monetary?: boolean;
}

const backendLinks = ["backend_url", "admin_url", "dashboard_url", "portal_url"];
const credentialFields = /(?:^|_)(?:token|cookie|password|passwd|pwd|passphrase|authorization|secret|api_key|access_key|private_key|monitor_key|session(?:_id|_key)?|device_id|username|user_name|login_name|account_id|user_id)(?:_|$)/i;
const credentialLabels = /^(?:账号|登录账号|账户名|用户名|手机号|邮箱|密码|访问令牌|密钥|登录凭据|用户 ID|账号 ID|Cookie|Token|Authorization)$/i;
const credentialsInText = /(?:\b(?:cookie|set-cookie|authorization|[\w-]*token|password|passwd|pwd|passphrase|api[_ -]?key|access[_ -]?key|private[_ -]?key|monitor[_ -]?key|session[_ -]?(?:id|key)|device[_ -]?id|secret|username|x[_-]local[_-]token)\b|密码|密钥|登录凭据|授权令牌)["']?\s*[:：=][^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*/gi;
const financeUnits = new Set<string>(financeFields.map(({ key }) => key));

function safeOrigin(value: string): string | undefined {
  try {
    const url = new URL(value);
    if ((url.protocol !== "https:" && url.protocol !== "http:") || url.username || url.password) return;
    return url.origin;
  } catch {
    return;
  }
}

export function safeDrawerText(text?: string | null): string {
  if (!text) return "";
  return text
    .replace(credentialsInText, "[凭据已隐藏]")
    .replace(/\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+/gi, "[凭据已隐藏]")
    .replace(/\beyJ[\w-]+\.[\w-]+\.[\w-]+\b/g, "[凭据已隐藏]")
    .replace(/\b(?:https?|wss?|socks5h?):\/\/[^\s<>"'，。；]+/gi, (value) => safeOrigin(value) ?? "[地址已隐藏]")
    .trim();
}

export function isDrawerMetricVisible(module: ModuleSnapshot, key: string, label = ""): boolean {
  const legacyAgency = module.category === "agency" && module.detail.trend_series == null;
  return !(legacyAgency && (key === "agentGoldSurplus" || (key === "money" && agencyTotalPoints(module)))) &&
    !credentialFields.test(key.replace(/([a-z0-9])([A-Z])/g, "$1_$2")) && !credentialLabels.test(label.trim());
}

export function drawerMetrics(module: ModuleSnapshot, financeDate: string): MetricItem[] {
  const metrics = isPlatformFinanceModule(module)
    ? [
      ...readPlatformFinanceMetrics(module, financeDate),
      ...module.detail.metrics.filter(({ key }) => !financeUnits.has(key)),
    ]
    : module.detail.metrics;
  const trendUnits = new Map(
    (module.category === "agency" ? getAgencyTrendSeries(module, ["registrations", "volume", "earnings", "expiring", "followups"]) : [])
      .filter(({ keys }) => keys.length === 1).map(({ keys, unit }) => [keys[0], unit]),
  );
  return metrics.filter(({ key, label }) => isDrawerMetricVisible(module, key, label)).map((metric) => {
    const period = financeFields.find((field) => "period" in field && field.period === metric.key);
    return {
      ...metric,
      label: period ? `${period.label}统计周期` : safeDrawerText(metric.label),
      unit: safeDrawerText(metric.unit || trendUnits.get(metric.key)) || null,
      value: safeDrawerText(metric.value) || "—",
    };
  });
}

function isTextReading(metric: MetricItem, value: string): boolean {
  return /(?:^svc_|_result$|^ssh_status$)/.test(metric.key) ||
    (metric.key === "http_status" && metric.numeric_value === 0 && value !== "0");
}

export function formatDrawerMetric(metric: MetricItem): string {
  const display = safeDrawerText(metric.value) || "—";
  if (isTextReading(metric, display)) return display;
  const financeNumber = financeUnits.has(metric.key) && /^-?\d+(?:\.\d+)?$/.test(display);
  const decimalReading = /^-?(?:0|[1-9]\d*)\.\d+$/.test(display) && !/(?:^|_)(?:id|code|version|address)(?:_|$)/i.test(metric.key);
  const value = metric.numeric_value ?? (financeNumber || decimalReading ? Number(display) : null);
  return value !== null && Number.isFinite(value) ? trendValueFormatter(metric.key, metric.unit)(value) : display;
}

const currencyUnits = /^(?:cny|rmb|usd|eur|hkd|twd|jpy|元|美元|港元|人民币|[¥￥$€]|\S*币)$/i;
const amountLabel = /(?:余额|金额|营收|收益|收入|佣金|返利|充值|流水|提成|销售额)$/;

function numericReading(metric: MetricItem): number | null {
  const raw = metric.value.trim();
  if (isTextReading(metric, raw)) return null;
  if (metric.numeric_value !== null) return Number.isFinite(metric.numeric_value) ? metric.numeric_value : null;
  if (/(?:^|_)(?:id|code|version|address)(?:_|$)/i.test(metric.key)) return null;
  let value = raw.replace(/^[¥￥$€]\s*/, "");
  const unit = metric.unit?.trim();
  if (unit && value.endsWith(unit)) value = value.slice(0, -unit.length).trimEnd();
  else if (!unit) value = value.replace(/\s*(?:元|个|条|人|单|次|件|台|笔|户|张|天|%)$/, "");
  if (!/^[-+]?\d+(?:\.\d+)?$/.test(value)) return null;
  const reading = Number(value);
  return Number.isFinite(reading) ? reading : null;
}

function isMoney(metric: MetricItem): boolean {
  const unit = metric.unit?.trim();
  return financeUnits.has(metric.key) || (unit ? currencyUnits.test(unit)
    : /^[¥￥$€]/.test(metric.value) || amountLabel.test(metric.label));
}

export function drawerMetricTone(metric: MetricItem): "zero" | "money" | undefined {
  const reading = numericReading(metric);
  if (reading === 0) return "zero";
  if (reading !== null && isMoney(metric)) return "money";
}

const financeOrder = ["finance_recharge_today", "finance_recharge_month", "finance_gateway_balance"];
const followupKeys = ["pending_tickets", "urgent_followups", "wages_visitCount", "account_expiring_7d",
  "sk5_expire_instance_count", "l2tp_expire_instance_count", "android_expire_instance_count"];
const followupPattern = /待处理|待办|未处理|未完成工单|待回访|急需回访|即将到期|天内到期|(?:异常|故障|告警)(?:数(?:量)?|条数|模块数)$/;
const mediaNumber = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });

function isFollowup(metric: MetricItem): boolean {
  return followupKeys.includes(metric.key) || followupPattern.test(metric.label);
}

export function drawerKpis(module: ModuleSnapshot, metrics: MetricItem[]): DrawerKpi[] {
  const selected = new Map<string, DrawerKpi>();
  const byKey = new Map(metrics.map((metric) => [metric.key, metric]));
  const followupDeclaration = module.detail.business_metrics?.need_visit;
  const declaredFollowupKeys = typeof followupDeclaration === "string" ? [followupDeclaration] : followupDeclaration ?? [];
  function add(metric?: MetricItem) {
    if (!metric || selected.has(metric.key) || selected.size >= 4) return;
    let status = metric.status;
    const reading = numericReading(metric);
    if (status === "ok" && (reading ?? 0) > 0 && (isFollowup(metric) || declaredFollowupKeys.includes(metric.key))) status = "warn";
    selected.set(metric.key, {
      key: metric.key, label: metric.label, value: formatDrawerMetric(metric), status,
      monetary: reading !== null && isMoney(metric),
    });
  }
  const collectionStatus: DrawerKpi = {
    key: ":collection-status", label: "采集状态", value: statusLabels[module.status], status: module.status,
  };
  if (isPlatformFinanceModule(module)) {
    financeOrder.forEach((key) => add(byKey.get(key)));
    selected.set(collectionStatus.key, collectionStatus);
    return [...selected.values()];
  }
  if (module.category === "agency") {
    const trends = getAgencyTrendSeries(module, ["registrations", "volume", "earnings", "followups"]);
    const forTrend = (id: AgencyTrendRole) => byKey.get(trends.find(({ style }) => style.id === id)?.keys[0] ?? "");
    if (module.detail.trend_series != null) {
      add(forTrend("balance"));
      add(forTrend("volume") ?? forTrend("registrations"));
      add(forTrend("earnings"));
      add(forTrend("followups"));
    } else {
      const byLabel = (pattern: RegExp) => metrics.find(({ label }) => pattern.test(label));
      add(forTrend("balance") ?? byLabel(/余额|可提现金额|可用资金/));
      add(byKey.get("orders_today") ?? byLabel(/(?:今日|当天).*(?:订单|开通|业务量|注册|新增|销量)/) ?? forTrend("volume") ?? forTrend("registrations"));
      add(byLabel(/(?:本月|当月|本期).*(?:佣金|收益|收入|业绩|提成)/) ?? forTrend("earnings"));
      const followups = metrics.filter(isFollowup);
      add(followups.find((metric) => metric.status === "warn" || metric.status === "error" || (numericReading(metric) ?? 0) > 0) ?? followups[0]);
    }
  }
  for (const key of module.detail.chart_series_keys) add(byKey.get(key));
  for (const metric of metrics) if (metric.numeric_value !== null) add(metric);
  if (selected.size < 4) selected.set(collectionStatus.key, collectionStatus);
  const duration = module.detail.collection?.duration_ms;
  if (selected.size < 4 && duration != null && Number.isFinite(duration) && duration >= 0) {
    selected.set(":duration", {
      key: ":duration", label: "最近采集耗时", value: trendValueFormatter("duration_ms")(duration), status: "ok",
    });
  }
  return [...selected.values()];
}

function credentialAction(action: ModuleAction): boolean {
  return action.input_type === "text_secret" || action.input_type === "credentials";
}

export function drawerActions(module: ModuleSnapshot): { primary: ModuleAction | undefined; secondary: ModuleAction[] } {
  const actions = module.actions.map((action) => ({
    ...action,
    label: safeDrawerText(action.label),
    placeholder: safeDrawerText(action.placeholder) || null,
  }));
  const paused = module.status === "auth_expired" || module.detail.collection?.paused;
  const refresh = actions.find(({ id }) => id === "force_poll");
  const browserLogin = actions.find(({ id }) => id === "browser_login");
  const update = actions.find(({ input_type }) => input_type === "text_secret");
  const recovery = [browserLogin, update, actions.find(({ input_type }) => input_type === "credentials")];
  const primary = paused ? recovery.find(Boolean) : refresh ?? recovery.find(Boolean);
  const prioritized = [...recovery, ...actions];
  const available = prioritized.filter((action): action is ModuleAction =>
    !!action && action !== primary && (!paused || action !== refresh),
  );
  const secondary = [...new Map(available.map((action) => [action.id, action])).values()];
  return { primary, secondary };
}

export function drawerBackendUrl(module: ModuleSnapshot): string | undefined {
  for (const key of backendLinks) {
    const metric = module.detail.metrics.find((item) => item.key === key);
    const url = metric && !/[?#]/.test(metric.value) && safeOrigin(metric.value);
    if (url) return url;
  }
  return undefined;
}

export function drawerCollectionFacts(module: ModuleSnapshot, metrics: MetricItem[], activeAttempt?: number) {
  const has = (key: string) => metrics.some((metric) => metric.key === key);
  const offers = (id: string) => module.actions.some((action) => action.id === id);
  let method = "模块配置";
  if (has("ssh_status") || has("ssh_alias")) method = "SSH 采集";
  else if (module.category === "website") method = "HTTP / HTTPS 探测";
  else if (offers("configure_login")) method = "接口采集 · 支持配置自动登录";
  else if (offers("browser_login")) method = "接口采集 · 支持浏览器登录";
  else if (module.actions.some(credentialAction) || isPlatformFinanceModule(module)) method = "接口采集 · 凭据鉴权";

  const collection = module.detail.collection;
  const interval = module.poll_interval_sec;
  let polling = "—";
  if (collection?.paused || module.status === "auth_expired") polling = "已挂起";
  else if (activeAttempt !== undefined || collection?.in_progress) polling = "采集中";
  else if (Number.isFinite(interval) && interval > 0) {
    polling = interval % 60 === 0 ? `每 ${mediaNumber.format(interval / 60)} 分钟` : `每 ${mediaNumber.format(interval)} 秒`;
  }
  const summaryCount = /^连续失败\s*(\d+)\s*次$/.exec(module.summary.sub_text.trim());
  const metricCount = metrics.find(({ key }) => key === "consecutive_failures")?.numeric_value;
  const count = collection?.consecutive_failures ?? metricCount ?? (summaryCount ? Number(summaryCount[1]) : undefined);
  const recentSuccess = collection?.result === "success" || collection?.result === "business_warning" || collection?.result === "check_warning";
  const consecutiveFailures = typeof count === "number" && Number.isSafeInteger(count) && count >= 0 ? count : recentSuccess ? 0 : undefined;
  return { method, polling, consecutiveFailures };
}
