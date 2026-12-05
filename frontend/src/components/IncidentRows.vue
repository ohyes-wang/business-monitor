<script setup lang="ts">
import type { AlertLevel, Incident } from "../types/contract";

defineProps<{
  incidents: Incident[];
  moduleNames: Record<string, string>;
  compact?: boolean;
}>();

const emit = defineEmits<{ (e: "select", incident: Incident): void }>();
const levelLabels: Record<AlertLevel, string> = { ok: "信息", warn: "预警", error: "故障" };
const dateTime = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const shortTime = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

function formatTime(timestamp: number) {
  return dateTime.format(timestamp * 1000);
}

function isoTime(timestamp: number) {
  return new Date(timestamp * 1000).toISOString();
}

function duration(incident: Incident): string {
  const end = incident.resolved_at ?? incident.last_seen_at;
  const seconds = Math.max(0, end - incident.first_seen_at);
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds % 86400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  if (days) return `${days} 天${hours ? ` ${hours} 小时` : ""}`;
  if (hours) return `${hours} 小时${minutes ? ` ${minutes} 分钟` : ""}`;
  if (minutes) return `${minutes} 分钟`;
  return `${seconds} 秒`;
}
</script>

<template>
  <ul class="incident-list" :class="{ 'incident-list-compact': compact }" aria-label="异常事件">
    <li
      v-for="incident in incidents"
      :key="incident.id"
      :data-incident-id="incident.id"
      :data-incident-status="incident.resolved_at === null ? 'active' : 'resolved'"
      :data-level="incident.level"
      class="incident-row"
    >
      <div class="incident-description">
        <div class="incident-identity">
          <span class="incident-severity" :class="`severity-${incident.level}`">{{ levelLabels[incident.level] }}</span>
          <button
            v-if="moduleNames[incident.module_id]"
            type="button"
            class="incident-module"
            :aria-label="`${moduleNames[incident.module_id]} · 查看采集诊断`"
            @click="emit('select', incident)"
          >{{ moduleNames[incident.module_id] }} <span class="incident-diagnostic">采集诊断 ›</span></button>
          <span v-else class="incident-module">{{ incident.module_id }}</span>
          <span class="incident-state">{{ incident.resolved_at === null ? "进行中" : "已恢复" }}</span>
          <span
            v-if="incident.dismissed_at !== null"
            class="incident-dismissed"
            :title="`关闭于 ${formatTime(incident.dismissed_at)}`"
          >提示已关闭</span>
        </div>
        <p class="incident-message">{{ incident.message }}</p>
      </div>
      <dl v-if="compact" class="incident-facts compact-facts">
        <div>
          <dt class="screen-reader-text">{{ incident.resolved_at === null ? "最近出现" : "恢复时间" }}</dt>
          <dd><time :datetime="isoTime(incident.resolved_at ?? incident.last_seen_at)">{{ shortTime.format((incident.resolved_at ?? incident.last_seen_at) * 1000) }}</time></dd>
        </div>
        <div><dt class="screen-reader-text">累计次数</dt><dd>{{ incident.occurrences }} 次</dd></div>
      </dl>
      <dl v-else class="incident-facts">
        <div><dt>首次出现</dt><dd><time :datetime="isoTime(incident.first_seen_at)">{{ formatTime(incident.first_seen_at) }}</time></dd></div>
        <div><dt>最近出现</dt><dd><time :datetime="isoTime(incident.last_seen_at)">{{ formatTime(incident.last_seen_at) }}</time></dd></div>
        <div v-if="incident.resolved_at !== null"><dt>恢复时间</dt><dd><time :datetime="isoTime(incident.resolved_at)">{{ formatTime(incident.resolved_at) }}</time></dd></div>
        <div><dt>持续时长</dt><dd>{{ duration(incident) }}</dd></div>
        <div><dt>累计次数</dt><dd>{{ incident.occurrences }} 次</dd></div>
      </dl>
    </li>
  </ul>
</template>

<style scoped>
.incident-list { margin: 0; padding: 0; list-style: none; }
.incident-row {
  --incident-text: var(--console-ink);
  --incident-copy: var(--console-ink);
  --incident-compact-copy: #bdcedb;
  --incident-secondary: var(--console-muted);
  --incident-link: var(--console-selection);
  --incident-state: var(--console-warning);
  display: grid;
  grid-template-columns: minmax(200px, 1fr) minmax(0, 512px);
  align-items: baseline;
  gap: 7px 20px;
  padding: 9px 9px 9px 8px;
  border-block-start: 1px solid var(--console-line);
  border-inline-start: 3px solid transparent;
  font-size: 12px;
}
.incident-row[data-incident-status="active"] {
  border-inline-start-color: var(--incident-state);
  background: var(--console-warning-bg);
}
.incident-row[data-incident-status="active"][data-level="error"] {
  --incident-state: var(--console-danger);
  background: var(--console-danger-bg);
}
.incident-row[data-incident-status="resolved"] {
  --incident-text: #a5b8c4;
  --incident-copy: #96abb8;
  --incident-compact-copy: var(--incident-copy);
  --incident-secondary: #889eac;
  --incident-link: #8cabb9;
  --incident-state: #8fafaa;
}
.incident-identity { display: flex; align-items: baseline; flex-wrap: wrap; gap: 2px 8px; }
.incident-severity {
  padding-inline: 4px;
  border-radius: 3px;
  color: var(--console-muted);
  background: #94a3b817;
  font-size: 11px;
  font-weight: 600;
}
.incident-severity.severity-warn { color: var(--console-warning); background: var(--console-warning-bg); }
.incident-severity.severity-error { color: var(--console-danger); background: var(--console-danger-bg); }
.incident-row[data-incident-status="resolved"] .incident-severity { color: var(--incident-state); background: #8fafaa18; }
.incident-module { padding: 0; border: 0; background: transparent; color: var(--incident-text); font: inherit; font-weight: 650; text-align: left; overflow-wrap: anywhere; }
button.incident-module { cursor: pointer; }
button.incident-module:hover { color: var(--console-selection); }
button.incident-module:focus-visible { outline: 2px solid var(--console-selection); outline-offset: 2px; }
.incident-diagnostic { margin-inline-start: 3px; color: var(--incident-link); font-size: 11px; font-weight: 450; white-space: nowrap; }
.incident-state { color: var(--incident-state); font-size: 11px; }
.incident-dismissed { color: var(--incident-secondary); font-size: 11px; }
.incident-message { margin: 3px 0 0; color: var(--incident-copy); line-height: 1.45; overflow-wrap: anywhere; }
.incident-facts { display: flex; justify-content: end; flex-wrap: wrap; gap: 5px 16px; margin: 0; }
.incident-facts dt { color: var(--incident-secondary); font-size: 11px; }
.incident-facts dd { margin: 0; color: var(--incident-text); font-variant-numeric: tabular-nums; white-space: nowrap; }
.incident-list-compact .incident-row { grid-template-columns: minmax(0, 1fr) auto; gap: 7px 11px; }
.incident-list-compact .incident-message { color: var(--incident-compact-copy); }
.compact-facts { position: relative; flex-direction: column; align-items: end; justify-content: start; gap: 4px; padding-top: 1px; font-size: 11px; }
.compact-facts time { color: var(--incident-secondary); }
.screen-reader-text { position: absolute; width: 1px; height: 1px; padding: 0; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
@container (max-width: 760px) {
  .incident-list:not(.incident-list-compact) .incident-row { grid-template-columns: 1fr; }
  .incident-list:not(.incident-list-compact) .incident-facts { justify-content: start; }
}
@container (max-width: 300px) {
  .incident-list-compact .incident-row { grid-template-columns: 1fr; }
  .compact-facts { flex-direction: row; justify-content: space-between; }
}
</style>
