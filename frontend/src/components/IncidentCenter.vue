<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import type { Incident } from "../types/contract";
import IncidentRows from "./IncidentRows.vue";
import IncidentDemoNotice from "./IncidentDemoNotice.vue";

const props = defineProps<{
  incidents: Incident[];
  moduleNames: Record<string, string>;
  active?: boolean;
  open: boolean;
  loading: boolean;
  failed: boolean;
  canAcknowledge?: boolean;
  acknowledging?: boolean;
  ackError?: string;
  canClearRecords?: boolean;
  clearingRecords?: boolean;
  clearRecordsFeedback?: { text: string; error: boolean };
  hasClearedRecords?: boolean;
}>();

const emit = defineEmits<{
  (e: "update:open", value: boolean): void;
  (e: "select", incident: Incident): void;
  (e: "retry"): void;
  (e: "acknowledge-all"): void;
  (e: "clear-records"): void;
}>();

const filters = [
  { value: "all", label: "全部", empty: "暂无异常事件" },
  { value: "active", label: "进行中", empty: "暂无进行中的事件" },
  { value: "resolved", label: "已恢复", empty: "暂无已恢复的事件" },
] as const;
const dialog = ref<HTMLDialogElement | null>(null);
const clearDialog = ref<HTMLDialogElement | null>(null);
const filter = ref<typeof filters[number]["value"]>("all");
const showAlertLog = ref(false);
const showDemo = ref(true);

const activeCount = computed(() => props.incidents.filter((incident) => incident.resolved_at === null).length);
const visibleIncidents = computed(() => props.incidents
  .filter((incident) => filter.value === "all" || (incident.resolved_at === null) === (filter.value === "active"))
  .sort((a, b) => {
    const byState = Number(a.resolved_at !== null) - Number(b.resolved_at !== null);
    const timeA = a.resolved_at ?? a.last_seen_at;
    const timeB = b.resolved_at ?? b.last_seen_at;
    return byState || timeB - timeA || b.id - a.id;
  }));
const clearedEmpty = computed(() => props.hasClearedRecords && props.incidents.length === 0);
const emptyMessage = computed(() => clearedEmpty.value ? "事件列表已清空" : filters.find((item) => item.value === filter.value)?.empty);
const showClearState = computed(() => !props.loading && !props.failed && !activeCount.value && filter.value !== "resolved");
const clearDisabled = computed(() => !props.canClearRecords || props.clearingRecords);
const clearLabel = computed(() => props.clearingRecords ? "正在清除…" : "清除全部记录");

function syncVisibility(open: boolean) {
  if (open && dialog.value && !dialog.value.open) dialog.value.showModal();
  else if (!open) dialog.value?.close();
}

onMounted(() => syncVisibility(props.open));
watch(() => props.open, syncVisibility, { flush: "post" });
watch(() => props.active, (active) => {
  if (active === false) clearDialog.value?.close();
});

function confirmClearRecords() {
  if (!clearDisabled.value) clearDialog.value?.showModal();
}

function clearRecords() {
  if (clearDisabled.value) return;
  clearDialog.value?.close();
  emit("clear-records");
}

function handleBackdropClick(event: MouseEvent) {
  const bounds = dialog.value?.getBoundingClientRect();
  if (bounds && (event.clientX < bounds.left || event.clientX > bounds.right ||
    event.clientY < bounds.top || event.clientY > bounds.bottom)) {
    emit("update:open", false);
  }
}

function chooseFilter(value: typeof filters[number]["value"]) {
  filter.value = value;
  showAlertLog.value = false;
}
</script>

<template>
  <section class="dashboard-panel incident-panel" aria-labelledby="incident-panel-title">
    <header class="incident-panel-header">
      <div class="incident-panel-title">
        <h2 id="incident-panel-title">异常事件中心</h2>
        <button type="button" class="incident-filter incident-expand" aria-haspopup="dialog" aria-controls="incident-center-dialog" @click="emit('update:open', true)">展开详情</button>
        <button v-if="!showDemo" type="button" class="incident-filter" @click="showDemo = true">演示提醒</button>
      </div>
      <div v-if="!(failed && !incidents.length)" class="incident-panel-stats">
        <span :class="{ 'has-active': activeCount > 0 }">{{ activeCount }} 条进行中</span>
        <span>{{ incidents.length - activeCount }} 条已恢复</span>
      </div>
      <div class="incident-toolbar panel-toolbar">
        <div class="panel-toolbar-filters" role="group" aria-label="异常事件状态筛选">
          <button
            v-for="item in filters"
            :key="item.value"
            type="button"
            class="incident-filter"
            :aria-pressed="!showAlertLog && filter === item.value"
            @click="chooseFilter(item.value)"
          >{{ item.label }}</button>
          <button v-if="$slots['alert-log']" type="button" class="incident-filter" :aria-pressed="showAlertLog" @click="showAlertLog = !showAlertLog">告警流水</button>
        </div>
        <div class="incident-list-actions">
          <button
            type="button"
            class="incident-filter acknowledge-all"
            :disabled="!canAcknowledge || acknowledging"
            title="关闭当前事件的告警提示，保留事件记录"
            @click="emit('acknowledge-all')"
          >{{ acknowledging ? "正在消除…" : "全部消除" }}</button>
          <button v-if="!showAlertLog" type="button" class="incident-filter clear-records" :disabled="clearDisabled"
            aria-haspopup="dialog" aria-controls="incident-clear-dialog" @click="confirmClearRecords">{{ clearLabel }}</button>
        </div>
      </div>
    </header>
    <div class="incident-panel-flow" :aria-busy="loading || !!acknowledging || !!clearingRecords" tabindex="0" aria-label="异常事件流">
      <p v-if="ackError" class="incident-load-error" role="alert">{{ ackError }}</p>
      <p v-if="clearRecordsFeedback" :class="clearRecordsFeedback.error ? 'incident-load-error' : 'incident-clear-feedback'"
        :role="clearRecordsFeedback.error ? 'alert' : 'status'">{{ clearRecordsFeedback.text }}</p>
      <IncidentDemoNotice v-if="showDemo && !showAlertLog" @dismiss="showDemo = false" />
      <slot v-if="showAlertLog" name="alert-log" />
      <template v-else>
        <p v-if="loading && !incidents.length" class="incident-empty" role="status">正在加载异常事件…</p>
        <div v-if="failed" class="incident-load-error" role="status">
          <span>异常事件加载失败，请重试。</span>
          <button type="button" class="incident-filter" @click="emit('retry')">重试</button>
        </div>
        <div v-if="showClearState" class="incident-clear" role="status">
          <span class="clear-indicator" aria-hidden="true">✓</span>
          <p>{{ clearedEmpty ? emptyMessage : hasClearedRecords ? "当前列表无进行中事件" : "当前无活跃异常" }}</p>
        </div>
        <h3 v-if="showClearState && visibleIncidents.length" class="incident-recovered-title">最近已恢复</h3>
        <p v-if="!loading && !failed && !showClearState && !visibleIncidents.length" class="incident-empty" role="status">{{ emptyMessage }}</p>
        <IncidentRows v-if="visibleIncidents.length" :incidents="visibleIncidents" :module-names="moduleNames" compact @select="emit('select', $event)" />
      </template>
    </div>
  </section>
  <dialog
    id="incident-center-dialog"
    ref="dialog"
    class="incident-center console-modal"
    aria-labelledby="incident-center-title"
    @cancel.prevent="emit('update:open', false)"
    @keydown.esc.stop.prevent="emit('update:open', false)"
    @click.self="handleBackdropClick"
  >
    <header class="incident-header">
      <h2 id="incident-center-title">异常事件中心</h2>
      <button type="button" class="incident-filter incident-close" autofocus @click="emit('update:open', false)">
        关闭 <span aria-hidden="true">×</span>
      </button>
    </header>
    <div v-if="open" class="incident-content" :aria-busy="loading || !!clearingRecords">
      <div class="incident-toolbar incident-dialog-toolbar">
        <div class="panel-toolbar-filters" role="group" aria-label="异常事件状态筛选">
          <button
            v-for="item in filters"
            :key="item.value"
            type="button"
            class="incident-filter"
            :aria-pressed="filter === item.value"
            @click="chooseFilter(item.value)"
          >{{ item.label }}</button>
        </div>
        <button type="button" class="incident-filter clear-records" :disabled="clearDisabled"
          aria-haspopup="dialog" aria-controls="incident-clear-dialog" @click="confirmClearRecords">{{ clearLabel }}</button>
      </div>
      <p v-if="clearRecordsFeedback" :class="clearRecordsFeedback.error ? 'incident-load-error' : 'incident-clear-feedback'"
        :role="clearRecordsFeedback.error ? 'alert' : 'status'">{{ clearRecordsFeedback.text }}</p>
      <IncidentDemoNotice v-if="showDemo" @dismiss="showDemo = false" />
      <button v-else type="button" class="incident-filter" @click="showDemo = true">演示提醒</button>
      <p v-if="loading && !incidents.length" class="incident-empty" role="status">正在加载异常事件…</p>
      <div v-if="failed" class="incident-load-error" role="status">
        <span>异常事件加载失败，请重试。</span>
        <button type="button" class="incident-filter" @click="emit('retry')">重试</button>
      </div>
      <p v-if="!loading && !failed && !visibleIncidents.length" class="incident-empty" role="status">{{ emptyMessage }}</p>
      <IncidentRows v-if="visibleIncidents.length" :incidents="visibleIncidents" :module-names="moduleNames" @select="emit('select', $event)" />
    </div>
  </dialog>
  <dialog
    id="incident-clear-dialog"
    ref="clearDialog"
    class="incident-clear-dialog console-modal"
    aria-labelledby="incident-clear-title"
    aria-describedby="incident-clear-description"
    @keydown.esc.stop
  >
    <h2 id="incident-clear-title">清除全部记录</h2>
    <p id="incident-clear-description">隐藏事件中心内所有进行中和已恢复的记录，范围包括其他筛选项。日志仍会保留，新事件会继续显示。</p>
    <div class="incident-clear-actions">
      <button type="button" class="incident-filter" autofocus @click="clearDialog?.close()">取消</button>
      <button type="button" class="incident-filter clear-records" :disabled="clearDisabled" @click="clearRecords">确认清除</button>
    </div>
  </dialog>
</template>

<style scoped>
.incident-center {
  container-type: inline-size;
  position: fixed;
  inset: clamp(12px, 5vh, 52px) 0 auto;
  width: min(calc(100% - 24px), 1080px);
  max-height: 88dvh;
  margin: 0 auto;
  padding: 0 clamp(14px, 4vw, 41px) 18px;
  overflow: auto;
  border-radius: 12px;
  scrollbar-width: thin;
  scrollbar-color: #385669 transparent;
}
.incident-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 16px 0;
  border-bottom: 1px solid var(--console-line);
}
.incident-header h2 { margin: 0; font-size: clamp(18px, 3vw, 26px); font-weight: 650; }
.incident-panel { display: flex; flex-direction: column; min-width: 0; min-height: 0; container-type: inline-size; }
.incident-panel-header { flex-shrink: 0; }
.incident-panel-title, .incident-panel-stats { display: flex; flex-wrap: wrap; align-items: center; }
.incident-panel-title { justify-content: space-between; gap: 4px 12px; }
.incident-panel-title h2 { margin: 0; font-size: 15px; font-weight: 650; letter-spacing: .02em; }
.incident-panel-stats { gap: 4px 12px; margin-top: 3px; color: var(--console-muted); font-size: 11px; }
.incident-panel-stats .has-active { color: var(--console-warning); }
.incident-panel-flow {
  flex: 0 1 auto;
  min-height: 0;
  max-height: 250px;
  overflow: auto;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  scrollbar-color: #3e6177 transparent;
  scrollbar-gutter: stable;
  border-top: 1px solid var(--console-line);
  padding-right: 3px;
}
.incident-panel-flow .incident-list :deep(.incident-row:first-child) { border-top: 0; }
.incident-clear { display: flex; align-items: center; gap: 9px; padding: 15px 1px; color: var(--console-ink); font-size: 13px; }
.incident-clear p { margin: 0; }
.clear-indicator { display: grid; place-items: center; width: 20px; height: 20px; border-radius: 50%; border: 1px solid #76cdbc66; color: #8fdbcb; font-size: 12px; }
.incident-recovered-title { padding: 0 0 6px; margin: 0; color: var(--console-muted); font-size: 11px; font-weight: 500; }
.incident-toolbar, .incident-load-error, .panel-toolbar-filters, .incident-list-actions { display: flex; align-items: baseline; flex-wrap: wrap; }
.incident-toolbar { gap: 5px; margin: 10px 0; }
.incident-filter {
  border: 1px solid transparent;
  border-radius: 3px;
  background: transparent;
  color: var(--console-muted);
  font: inherit;
}
.incident-filter { padding: 6px 9px; font-size: 12px; cursor: pointer; }
.panel-toolbar, .incident-dialog-toolbar { justify-content: space-between; }
.panel-toolbar { gap: 4px 8px; margin: 4px 0; }
.panel-toolbar-filters { gap: 2px; }
.incident-list-actions { gap: 4px; }
.panel-toolbar .incident-filter, .incident-panel-title .incident-filter { padding: 4px 6px; font-size: 11px; white-space: nowrap; }
.incident-expand { color: var(--console-selection); }
.acknowledge-all { border-color: #936d43; color: var(--console-warning); }
.incident-filter:disabled { opacity: .45; cursor: default; }
.incident-close { flex-shrink: 0; }
.incident-close span { margin-inline-start: 4px; font-size: 15px; }
.incident-filter:is(:hover:not(:disabled), [aria-pressed="true"]) { color: var(--console-ink); background: var(--console-selection-bg); }
.acknowledge-all:hover:not(:disabled) { background: var(--console-warning-bg); color: var(--console-warning); }
.clear-records { border-color: var(--console-modal-border); }
.clear-records:hover:not(:disabled) { background: var(--console-danger-bg); color: var(--console-danger); }
.incident-filter:focus-visible, .incident-panel-flow:focus-visible {
  outline: 2px solid var(--console-selection);
  outline-offset: 1px;
}
.incident-empty, .incident-load-error { margin: 0; padding: 14px 0; font-size: 12px; color: var(--console-muted); }
.incident-load-error { gap: 8px; color: var(--console-warning); }
.incident-clear-feedback { margin: 0; padding: 7px 0; font-size: 12px; color: var(--console-quiet-ok); }
.incident-clear-dialog { width: min(430px, calc(100vw - 24px)); padding: 18px; border-radius: 10px; }
.incident-clear-dialog h2 { margin: 0; font-size: 17px; }
.incident-clear-dialog p { margin: 10px 0 16px; color: var(--console-muted); font-size: 13px; line-height: 1.55; }
.incident-clear-actions { display: flex; justify-content: end; gap: 6px; }
@media (max-width: 979px), (max-height: 819px) {
  .incident-panel-flow { overscroll-behavior: auto; }
}
</style>
