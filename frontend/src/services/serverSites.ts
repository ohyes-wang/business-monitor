import type { MetricItem, ModuleSnapshot, ModuleStatus } from "../types/contract";

export interface ServerSiteCheck {
  id: string;
  label: string;
  url: string;
  host: string;
  result?: MetricItem;
  httpStatus?: MetricItem;
  latency?: MetricItem;
  latencyKey: string;
  status: ModuleStatus;
}

function siteHost(url: string): string {
  try {
    const address = new URL(url);
    if (address.protocol === "https:" || address.protocol === "http:") return address.host;
  } catch {
    // An invalid configured URL can still have a probe failure to display.
  }
  return "";
}

export function hasCurrentServerSamples(module: ModuleSnapshot): boolean {
  // A scheduler-level poll failure keeps the previous snapshot's metrics for inspection.
  return module.status !== "stale" && module.status !== "auth_expired"
    && !(module.status === "error" && module.summary.alert_fingerprint?.startsWith("poll_"));
}

export function readServerSiteChecks(module: ModuleSnapshot): ServerSiteCheck[] {
  if (module.category !== "server") return [];

  const items = new Map(module.detail.metrics.map((metric) => [metric.key, metric]));
  const current = hasCurrentServerSamples(module);
  return module.detail.metrics.flatMap((metric) => {
    const id = /^site_([a-z0-9_-]+)_url$/.exec(metric.key)?.[1];
    if (!id) return [];

    const url = metric.value.trim();
    const prefix = `site_${id}`;
    const result = items.get(`${prefix}_result`);
    const latencyKey = `${prefix}_latency_ms`;
    return [{
      id,
      label: id === "main" ? "主站" : id.toUpperCase(),
      url,
      host: siteHost(url),
      result,
      httpStatus: items.get(`${prefix}_http_status`),
      latency: items.get(latencyKey),
      latencyKey,
      status: current ? result?.status ?? "stale" : "stale",
    }];
  });
}

export function readWebsiteCheck(module: ModuleSnapshot): ServerSiteCheck | undefined {
  const site = module.detail.site_check;
  if (module.category !== "website" || !site) return;
  const metrics = new Map(module.detail.metrics.map((metric) => [metric.key, metric]));
  const latencyKey = site.latency_key ?? "response_ms";
  const result = metrics.get(site.result_key ?? "result");
  const current = hasCurrentServerSamples(module);
  return {
    id: module.module_id,
    label: module.name,
    url: site.url,
    host: siteHost(site.url),
    result: current ? result : undefined,
    httpStatus: current ? metrics.get(site.http_status_key ?? "http_status") : undefined,
    latency: current ? metrics.get(latencyKey) : undefined,
    latencyKey,
    status: current ? site.status : module.status,
  };
}

export function readModuleSiteChecks(module: ModuleSnapshot): ServerSiteCheck[] {
  const site = readWebsiteCheck(module);
  return site ? [site] : readServerSiteChecks(module);
}
