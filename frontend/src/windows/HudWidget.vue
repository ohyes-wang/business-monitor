<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { getCurrentWebviewWindow } from "@tauri-apps/api/webviewWindow";
import {
  isPermissionGranted,
  requestPermission,
  sendNotification,
} from "@tauri-apps/plugin-notification";
import DismissAlertButton from "../components/DismissAlertButton.vue";
import {
  fetchSummarySnapshot,
  WsChannelClient,
  type WsConnectionState,
} from "../services/client";
import type {
  DesktopNotificationEvent,
  GlobalStats,
  SummaryModuleSnapshot,
  WsMessage,
} from "../types/contract";

const hudRootRef = ref<HTMLElement | null>(null);
const modules = ref<Record<string, SummaryModuleSnapshot>>({});
const globalStats = ref<GlobalStats>({
  server_ok: 0,
  server_total: 0,
  website_ok: 0,
  website_total: 0,
  agency_ok: 0,
  agency_total: 0,
  agency_balance_total: 0,
  alert_count: 0,
  total_modules: 0,
  healthy_modules: 0,
  global_muted_until: null,
});

const wsState = ref<WsConnectionState>("connecting");
const backendStatus = ref<"starting" | "ready" | "reconnecting" | "failed">("starting");
const backendMessage = ref("");
const clickThrough = ref(false);
const menuOpen = ref(false);

let summaryClient: WsChannelClient | null = null;
let resizeObserver: ResizeObserver | null = null;
let unlistenClickThrough: UnlistenFn | null = null;
let unlistenBackendStatus: UnlistenFn | null = null;
let lastWidth = 0;
let lastHeight = 0;

const alertItems = computed(() => {
  return Object.values(modules.value)
    .filter((m) => m.status !== "ok")
    .sort((a, b) => {
      const order: Record<string, number> = {
        auth_expired: 0,
        error: 1,
        warn: 2,
        stale: 3,
      };
      return (order[a.status] ?? 9) - (order[b.status] ?? 9);
    });
});

const openAlerts = computed(() => alertItems.value.filter((m) => !m.summary.alert_dismissed));
const visibleAlerts = computed(() => openAlerts.value.slice(0, 3));
const overflowCount = computed(() => Math.max(0, openAlerts.value.length - 3));

const overallLevel = computed(() => {
  if (backendStatus.value === "failed") {
    return "error";
  }
  if (alertItems.value.some((m) => m.status === "error" || m.status === "auth_expired")) {
    return "error";
  }
  if (backendStatus.value === "reconnecting" || alertItems.value.length > 0) {
    return "warn";
  }
  return "ok";
});

const hudNumberFormatter = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

const capsuleText = computed(() => {
  if (backendStatus.value === "failed") {
    return backendMessage.value || "后端异常停止，请检查或退出重启";
  }
  if (backendStatus.value === "reconnecting") {
    return backendMessage.value || "后端异常恢复中...";
  }
  if (wsState.value === "reconnecting" || wsState.value === "disconnected") {
    return "采集引擎连接中...";
  }
  const s = globalStats.value;
  const agencyConfiguredTotal = s.agency_configured_total ?? s.agency_total;
  if (!s.total_modules && agencyConfiguredTotal === 0) {
    return "暂无启用监控模块";
  }
  const withdrawable = s.cny_withdrawable_source_count === 0 ? undefined : s.cny_withdrawable_total;
  const balance = withdrawable !== undefined && Number.isFinite(withdrawable)
    ? `¥${hudNumberFormatter.format(withdrawable)}`
    : "—";
  return `可提 ${balance} · 待办 ${s.pending_todo_count ?? "—"} · 异常 ${s.alert_count}`;
});

async function dispatchDesktopNotification(ev: DesktopNotificationEvent) {
  try {
    let granted = await isPermissionGranted();
    if (!granted) {
      const permission = await requestPermission();
      granted = permission === "granted";
    }
    if (granted) {
      sendNotification({ title: ev.title, body: ev.body });
    }
  } catch {
    // 非 Tauri 环境或未授权时静默忽略
  }
}

function handleWsMessage(msg: WsMessage) {
  if (msg.type === "initial_snapshot") {
    const nextMap: Record<string, SummaryModuleSnapshot> = {};
    for (const m of msg.modules) {
      nextMap[m.module_id] = m;
    }
    modules.value = nextMap;
    globalStats.value = msg.global_stats;
  } else if (msg.type === "snapshot_update") {
    modules.value = {
      ...modules.value,
      [msg.module.module_id]: msg.module,
    };
    globalStats.value = msg.global_stats;
  } else if (msg.type === "global_stats_update") {
    globalStats.value = msg.global_stats;
  } else if (msg.type === "desktop_notify") {
    void dispatchDesktopNotification(msg.notification);
  }
}

function handleAlertDismissed(moduleId: string, alertKey: string) {
  const current = modules.value[moduleId];
  if (current?.summary.alert_key !== alertKey) return;
  current.summary.alert_dismissed = true;
}

async function syncHudWindowSize() {
  await nextTick();
  const el = hudRootRef.value;
  if (!el) return;
  const rect = el.getBoundingClientRect();
  const width = Math.max(120, Math.ceil(rect.width) + 4);
  const height = Math.max(36, Math.ceil(rect.height) + 4);
  if (width === lastWidth && height === lastHeight) return;
  lastWidth = width;
  lastHeight = height;
  try {
    await invoke("resize_hud", { width, height });
  } catch {
    // 非 Tauri 环境忽略
  }
}

async function openDashboard(moduleId: string | null = null) {
  menuOpen.value = false;
  try {
    await invoke("open_dashboard_module", { moduleId });
  } catch {
    // ignore
  }
}

async function enableClickThrough() {
  menuOpen.value = false;
  try {
    await invoke("set_hud_click_through", { enabled: true });
  } catch {
    // ignore
  }
}

async function hideHud() {
  menuOpen.value = false;
  try {
    await invoke("toggle_hud_visible");
  } catch {
    // ignore
  }
}

function handleDragMouseDown(ev: MouseEvent) {
  if (ev.button !== 0) return;
  const target = ev.target as HTMLElement | null;
  if (target?.closest("button")) return;
  menuOpen.value = false;
  void getCurrentWebviewWindow().startDragging().catch(() => {});
}

function handleContextMenu() {
  menuOpen.value = !menuOpen.value;
}

watch([visibleAlerts, menuOpen, capsuleText, clickThrough], () => {
  void syncHudWindowSize();
});

onMounted(async () => {
  try {
    const snap = await fetchSummarySnapshot();
    const nextMap: Record<string, SummaryModuleSnapshot> = {};
    for (const m of snap.modules) {
      nextMap[m.module_id] = m;
    }
    modules.value = nextMap;
    globalStats.value = snap.global_stats;
  } catch {
    // 后端尚未完全就绪时交由 WS 重连自动拉起
  }

  summaryClient = new WsChannelClient("summary", handleWsMessage, (state) => {
    wsState.value = state;
  });
  void summaryClient.connect();

  try {
    unlistenClickThrough = await listen<boolean>("hud:click-through-changed", (event) => {
      clickThrough.value = Boolean(event.payload);
      if (clickThrough.value) {
        menuOpen.value = false;
      }
    });
  } catch {
    // ignore
  }

  try {
    unlistenBackendStatus = await listen<{ status?: string; message?: string }>(
      "backend:status",
      (event) => {
        const nextStatus = event.payload?.status;
        if (
          nextStatus === "starting" ||
          nextStatus === "ready" ||
          nextStatus === "reconnecting" ||
          nextStatus === "failed"
        ) {
          backendStatus.value = nextStatus;
        }
        backendMessage.value = event.payload?.message || "";
        if (nextStatus === "ready") {
          void fetchSummarySnapshot()
            .then((snap) => {
              const nextMap: Record<string, SummaryModuleSnapshot> = {};
              for (const m of snap.modules) {
                nextMap[m.module_id] = m;
              }
              modules.value = nextMap;
              globalStats.value = snap.global_stats;
            })
            .catch(() => {});
        }
      }
    );
  } catch {
    // ignore
  }

  if (hudRootRef.value && typeof ResizeObserver !== "undefined") {
    resizeObserver = new ResizeObserver(() => {
      void syncHudWindowSize();
    });
    resizeObserver.observe(hudRootRef.value);
  }
  void syncHudWindowSize();
});

onUnmounted(() => {
  summaryClient?.disconnect();
  resizeObserver?.disconnect();
  unlistenClickThrough?.();
  unlistenBackendStatus?.();
});
</script>

<template>
  <div ref="hudRootRef" class="hud-root" @contextmenu.prevent="handleContextMenu">
    <div
      class="hud-capsule"
      :class="`hud-${overallLevel}`"
      @mousedown="handleDragMouseDown"
    >
      <span class="status-dot" :class="`dot-${overallLevel}`"></span>
      <span class="hud-capsule-text" :title="capsuleText">{{ capsuleText }}</span>
      <span v-if="clickThrough" class="hud-lock-tag">已穿透</span>
      <button type="button" class="hud-open-btn" @click.stop="openDashboard(null)">
        大屏
      </button>
    </div>

    <div v-if="visibleAlerts.length > 0" class="hud-alerts">
      <div
        v-for="item in visibleAlerts"
        :key="item.module_id"
        class="hud-alert-row"
        @click="openDashboard(item.module_id)"
      >
        <span class="status-dot" :class="`dot-${item.status}`"></span>
        <span class="hud-alert-name">{{ item.name }}</span>
        <span class="hud-alert-msg">{{ item.summary.alert_msg || item.summary.sub_text }}</span>
        <DismissAlertButton
          v-if="item.summary.alert_key"
          :key="item.summary.alert_key"
          :module-id="item.module_id"
          :alert-key="item.summary.alert_key"
          @dismissed="handleAlertDismissed"
        />
      </div>
      <div
        v-if="overflowCount > 0"
        class="hud-alert-more"
        @click="openDashboard(null)"
      >
        +{{ overflowCount }} 条异常（点击打开大屏）
      </div>
    </div>

    <div v-if="menuOpen" class="hud-menu">
      <button type="button" class="hud-menu-item" @click="openDashboard(null)">
        打开监控大屏
      </button>
      <button type="button" class="hud-menu-item" @click="enableClickThrough">
        锁定悬浮窗（鼠标穿透）
      </button>
      <button type="button" class="hud-menu-item" @click="hideHud">
        隐藏悬浮窗
      </button>
    </div>
  </div>
</template>
