<script setup lang="ts">
import { computed } from "vue";
import type { ModuleAction, ModuleSnapshot } from "../types/contract";
import DismissAlertButton from "./DismissAlertButton.vue";

const props = defineProps<{
  module: ModuleSnapshot;
  selected?: boolean;
  compact?: boolean;
}>();

const emit = defineEmits<{
  (e: "select", moduleId: string): void;
  (e: "trigger-action", module: ModuleSnapshot, action: ModuleAction): void;
  (e: "alert-dismissed", moduleId: string, alertKey: string): void;
}>();

const statusLabelMap: Record<string, string> = {
  ok: "正常",
  warn: "预警",
  error: "故障",
  auth_expired: "凭证失效",
  stale: "数据陈旧",
};

const quickActions = computed(() => props.module.actions.slice(0, 3));

const sshResourceFields = [
  { key: "cpu", label: "CPU" },
  { key: "memory", label: "内存" },
  { key: "disk", label: "系统盘" },
];

const metricsByKey = computed(() => new Map(props.module.detail.metrics.map((metric) => [metric.key, metric])));
const sshAlias = computed(() => props.module.category === "server" ? metricsByKey.value.get("ssh_alias") : undefined);
const sshStatus = computed(() => metricsByKey.value.get("ssh_status"));
const sshResources = computed(() => sshResourceFields.map((field) => ({
  ...field,
  metric: metricsByKey.value.get(field.key),
})));

function siteHost(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

const sshSites = computed(() => props.module.detail.metrics.flatMap((metric) => {
  const id = /^site_(.+)_url$/.exec(metric.key)?.[1];
  if (!id || !metric.value) return [];
  const prefix = `site_${id}_`;
  const url = metric.value;
  return [{
    id,
    label: id === "main" ? "主站" : id.toUpperCase(),
    url,
    host: siteHost(url),
    result: metricsByKey.value.get(`${prefix}result`),
    httpStatus: metricsByKey.value.get(`${prefix}http_status`)?.value,
    latency: metricsByKey.value.get(`${prefix}latency_ms`)?.value,
  }];
}));

const formattedTime = computed(() => {
  if (!props.module.updated_at) return "-";
  return new Date(props.module.updated_at * 1000).toLocaleTimeString("zh-CN", {
    hour12: false,
  });
});

const isMuted = computed(() => {
  return Boolean(props.module.muted_until && props.module.muted_until * 1000 > Date.now());
});
</script>

<template>
  <div
    class="module-card"
    :class="[`status-${module.status}`, { selected, compact, 'ssh-server-card': sshAlias }]"
    :data-agency-id="module.category === 'agency' ? module.module_id : undefined"
    :data-server-id="sshAlias ? module.module_id : undefined"
    @click="emit('select', module.module_id)"
  >
    <div class="card-top">
      <div class="card-title-row">
        <span class="status-dot" :class="`dot-${module.status}`"></span>
        <span class="card-name">{{ module.name }}</span>
      </div>
      <span class="status-pill" :class="`pill-${module.status}`">
        {{ statusLabelMap[module.status] || module.status }}
      </span>
    </div>

    <div v-if="sshAlias" class="ssh-card-meta">
      <span class="ssh-alias" :title="sshAlias.value">{{ sshAlias.value }}</span>
      <span :class="sshStatus ? `text-${sshStatus.status}` : 'mini-k'">SSH {{ sshStatus?.value ?? "—" }}</span>
    </div>
    <div v-else class="card-badge-row">
      <div class="badge-main">
        <span class="badge-label">{{ module.summary.badge_label }}</span>
        <span class="badge-value">{{ module.summary.badge_value }}</span>
      </div>
      <div class="card-sub">{{ module.summary.sub_text }}</div>
    </div>

    <div v-if="!module.summary.alert_dismissed && (module.summary.alert_msg || module.summary.alert_key)" class="card-alert-msg">
      <span>{{ module.summary.alert_msg || statusLabelMap[module.status] }}</span>
      <DismissAlertButton
        v-if="module.summary.alert_key"
        :key="module.summary.alert_key"
        :module-id="module.module_id"
        :alert-key="module.summary.alert_key"
        @dismissed="(id, key) => emit('alert-dismissed', id, key)"
      />
    </div>

    <div v-if="sshAlias" class="card-metrics-mini ssh-resources">
      <div v-for="resource in sshResources" :key="resource.key" class="mini-metric">
        <span class="mini-k">{{ resource.label }}</span>
        <span class="mini-v" :class="resource.metric ? `text-${resource.metric.status}` : 'mini-k'">
          {{ resource.metric?.numeric_value != null ? resource.metric.value : "—" }}
        </span>
      </div>
    </div>
    <div v-else class="card-metrics-mini">
      <div v-for="m in module.detail.metrics.slice(0, 3)" :key="m.key" class="mini-metric">
        <span class="mini-k">{{ m.label }}</span>
        <span class="mini-v" :class="`text-${m.status}`">{{ m.value }}</span>
      </div>
    </div>

    <ul v-if="sshAlias && sshSites.length" class="ssh-site-list" aria-label="站点探测">
      <li v-for="site in sshSites" :key="site.id" class="ssh-site-row">
        <div class="ssh-site-identity">
          <span class="ssh-site-label">{{ site.label }}</span>
          <span class="ssh-site-host" :title="site.url">{{ site.host }}</span>
        </div>
        <div class="ssh-site-readout">
          <span :class="site.result ? `text-${site.result.status}` : 'mini-k'">{{ site.result?.value ?? "—" }}</span>
          <span class="ssh-site-stats">
            <span>{{ site.httpStatus ?? "—" }}</span>
            <span>{{ site.latency ?? "—" }}</span>
          </span>
        </div>
      </li>
    </ul>

    <div class="card-footer" @click.stop>
      <span class="card-time">
        {{ formattedTime }}
        <span v-if="isMuted" class="mute-tag">已静音</span>
      </span>
      <div class="card-quick-actions">
        <button
          v-for="act in quickActions"
          :key="act.id"
          type="button"
          class="btn-xs"
          @click="emit('trigger-action', module, act)"
        >
          {{ act.label }}
        </button>
      </div>
    </div>
  </div>
</template>
