import { invoke } from "@tauri-apps/api/core";
import type {
  ActionResult,
  AlertEvent,
  DailyReportPreview,
  DailyReportSendResult,
  HistoryPoint,
  Incident,
  IncidentWindow,
  ModuleSnapshot,
  SnapshotResponse,
  SummaryModuleSnapshot,
  WsMessage,
} from "../types/contract";

export interface BackendConfig {
  base_url: string;
  ws_url: string;
  token: string;
}

export function getBackendConfig(): Promise<BackendConfig> {
  return invoke<BackendConfig>("get_backend_config");
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const cfg = await getBackendConfig();
  const headers = new Headers(init?.headers || {});
  headers.set("X-Local-Token", cfg.token);
  if (init?.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const resp = await fetch(`${cfg.base_url}${path}`, {
    ...init,
    headers,
    cache: "no-store",
  });
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${text}`);
  }
  return (await resp.json()) as T;
}

export function fetchSummarySnapshot(): Promise<SnapshotResponse<SummaryModuleSnapshot>> {
  return apiFetch("/api/v1/snapshot?view=summary");
}

export function fetchDetailSnapshot(): Promise<SnapshotResponse<ModuleSnapshot>> {
  return apiFetch("/api/v1/snapshot?view=detail");
}

export function fetchModuleHistory(
  moduleId: string,
  metricKey: string,
  hours = 24,
  signal?: AbortSignal,
  plot?: { limit: number; sumKeys: string[]; policy?: string },
): Promise<{ module_id: string; metric_key: string; points: HistoryPoint[]; sample_count?: number }> {
  const params = new URLSearchParams({ metric_key: metricKey, hours: String(hours) });
  if (plot) {
    params.set("max_points", String(plot.limit));
    for (const key of plot.sumKeys) params.append("sum_key", key);
    if (plot.policy) params.set("counter_policy", plot.policy);
  }
  return apiFetch(`/api/v1/history/${encodeURIComponent(moduleId)}?${params.toString()}`, { signal });
}

export function executeModuleAction(
  moduleId: string,
  actionId: string,
  payload: Record<string, unknown> = {}
): Promise<ActionResult> {
  return apiFetch(`/api/v1/modules/${encodeURIComponent(moduleId)}/action`, {
    method: "POST",
    body: JSON.stringify({ action_id: actionId, payload }),
  });
}

export function fetchAlerts(limit = 100): Promise<{ alerts: AlertEvent[] }> {
  return apiFetch(`/api/v1/alerts?limit=${limit}`);
}

export function fetchIncidents(): Promise<{ incidents: Incident[]; cleared_through_id?: number }> {
  return apiFetch("/api/v1/incidents?visible_only=true");
}

export function clearIncidentRecords(): Promise<{ cleared_through_id: number }> {
  return apiFetch("/api/v1/incidents/clear", { method: "POST" });
}

export function fetchIncidentWindow(moduleId: string, hours: number, signal: AbortSignal): Promise<IncidentWindow> {
  return apiFetch(`/api/v1/incidents/${encodeURIComponent(moduleId)}/timeline?hours=${hours}`, { signal });
}

export function ackAlert(alertId: number): Promise<{ ok: boolean; alert_id: number }> {
  return apiFetch(`/api/v1/alerts/${alertId}/ack`, { method: "POST" });
}

export function setSystemMute(durationSec: number): Promise<{ ok: boolean; global_muted_until: number | null }> {
  return apiFetch("/api/v1/system/mute", {
    method: "POST",
    body: JSON.stringify({ duration_sec: durationSec }),
  });
}

export function triggerPollAll(): Promise<{ ok: boolean }> {
  return apiFetch("/api/v1/system/poll-all", { method: "POST" });
}

export function previewDailyReport(): Promise<DailyReportPreview> {
  return apiFetch("/api/v1/system/daily-report/preview", { method: "POST" });
}

export function sendDailyReport(): Promise<DailyReportSendResult> {
  return apiFetch("/api/v1/system/daily-report/send", { method: "POST" });
}

export type WsConnectionState = "disconnected" | "connecting" | "connected" | "reconnecting";

export class WsChannelClient {
  private ws: WebSocket | null = null;
  private manualClose = false;
  private reconnectTimer: number | null = null;
  private attempt = 0;
  private generation = 0;
  private opening: Promise<void> | null = null;

  constructor(
    private readonly channel: "summary" | "detail",
    private readonly onMessage: (msg: WsMessage) => void,
    private readonly onStateChange?: (state: WsConnectionState) => void
  ) {}

  connect(): Promise<void> {
    this.manualClose = false;
    this.clearTimer();
    if (this.opening) return this.opening;
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return Promise.resolve();
    }

    this.onStateChange?.(this.attempt > 0 ? "reconnecting" : "connecting");
    const generation = ++this.generation;
    this.opening = this.open(generation).catch(() => {
      if (generation === this.generation) this.scheduleReconnect();
    }).finally(() => {
      if (generation === this.generation) this.opening = null;
    });
    return this.opening;
  }

  private async open(generation: number): Promise<void> {
    const cfg = await getBackendConfig();
    if (generation !== this.generation) return;

    const url = `${cfg.ws_url}?channel=${this.channel}&token=${encodeURIComponent(cfg.token)}`;
    const socket = new WebSocket(url);
    this.ws = socket;

    socket.onopen = () => {
      if (socket !== this.ws) return;
      this.attempt = 0;
      this.onStateChange?.("connected");
    };

    socket.onmessage = (ev) => {
      if (socket !== this.ws) return;
      try {
        const parsed = JSON.parse(String(ev.data)) as WsMessage;
        this.onMessage(parsed);
      } catch {
        // 忽略格式异常消息
      }
    };

    socket.onerror = () => {
      // onclose 会统一处理重连
    };

    socket.onclose = () => {
      if (this.ws !== socket) return;
      this.ws = null;
      this.scheduleReconnect();
    };
  }

  disconnect(): void {
    this.manualClose = true;
    this.generation++;
    this.opening = null;
    this.attempt = 0;
    this.clearTimer();
    if (this.ws) {
      const socket = this.ws;
      this.ws = null;
      try {
        socket.close(1000, "client disconnect");
      } catch {
        // ignore
      }
    }
    this.onStateChange?.("disconnected");
  }

  private scheduleReconnect(): void {
    this.clearTimer();
    this.attempt += 1;
    const delayMs = Math.min(1000 * 2 ** (this.attempt - 1), 15000);
    this.onStateChange?.("reconnecting");
    this.reconnectTimer = window.setTimeout(() => {
      if (!this.manualClose) {
        void this.connect();
      }
    }, delayMs);
  }

  private clearTimer(): void {
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }
}
