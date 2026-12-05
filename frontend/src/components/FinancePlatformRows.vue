<script setup lang="ts">
import { computed } from "vue";
import { financeFields, financePartialReason, financeStatusLabel, isLastValidFinanceMetric, readPlatformFinanceMetrics } from "../services/platformFinance";
import type { CollectionFeedbackMap } from "../services/collectionFeedback";
import type { ModuleSnapshot } from "../types/contract";

const props = defineProps<{
  modules: ModuleSnapshot[];
  configuredTotal: number;
  completeTotal: number;
  feedback: CollectionFeedbackMap;
  activePolls?: Record<string, string | undefined>;
  date: string;
  selectedModuleId: string | null;
  drawerModuleId?: string | null;
}>();
const emit = defineEmits<{ select: [moduleId: string]; inspectIssues: [] }>();
const clock = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

const rows = computed(() => props.modules.map((module) => {
  const amounts = readPlatformFinanceMetrics(module, props.date);
  return {
    module,
    status: financeStatusLabel(module),
    amounts,
    reason: financePartialReason(module, amounts),
  };
}));
</script>

<template>
  <section class="finance-platforms" aria-labelledby="finance-platform-heading">
    <header><h3 id="finance-platform-heading">自营平台</h3>
      <button type="button" class="finance-coverage" :disabled="completeTotal >= configuredTotal" @click="emit('inspectIssues')">自营采集完整 {{ completeTotal }}/{{ configuredTotal }}</button>
    </header>
    <p v-if="!rows.length" class="finance-state">等待首次采集</p>
    <div class="finance-columns" aria-hidden="true">
      <span>平台</span>
      <span v-for="field in financeFields" :key="field.key" class="finance-amount-heading">{{ field.label }}</span>
      <span>采集状态</span>
    </div>
    <button
      v-for="{ module, status, amounts, reason } in rows"
      :key="module.module_id"
      class="finance-row"
      :data-drawer-selected="drawerModuleId === module.module_id ? '' : undefined"
      :data-collecting-result="feedback[module.module_id]?.id"
      type="button"
      :aria-pressed="selectedModuleId === module.module_id"
      @click="emit('select', module.module_id)"
    >
      <strong :title="module.name">{{ module.name }}</strong>
      <span v-for="metric in amounts" :key="metric.key" class="finance-amount">
        <span class="finance-amount-label">{{ metric.label }}</span>
        <span class="finance-reading" :class="{ 'finance-changed': feedback[module.module_id]?.amounts.includes(metric.key) }" :title="metric.value">{{ metric.value }}</span>
        <small v-if="isLastValidFinanceMetric(metric)" class="finance-last-valid">上次有效</small>
      </span>
      <span class="finance-state" :class="`finance-state-${module.status}`">
        <span class="finance-state-label">{{ activePolls?.[module.module_id] ? '采集中' : status }}</span>
        <time>{{ clock.format(module.updated_at * 1000) }}</time>
      </span>
      <small v-if="reason" class="finance-note">{{ module.name }} · {{ reason }}</small>
    </button>
  </section>
</template>

<style scoped>
.finance-platforms { flex: none; min-width: 0; border-top: 1px solid var(--console-line); margin-top: 7px; padding-top: 5px; container: finance-summary / inline-size; }
.finance-platforms h3 { margin: 0 0 3px; font-size: 12px; font-weight: 640; }
.finance-platforms header { display: flex; flex-wrap: wrap; align-items: baseline; gap: 3px 10px; }
.finance-coverage { border: 0; background: none; color: var(--console-muted); font: inherit; font-size: 11px; padding: 0; }
.finance-coverage:enabled { cursor: pointer; color: var(--console-amber); text-decoration: underline dotted; text-underline-offset: 3px; }
.finance-note { grid-column: 1 / -1; color: var(--console-amber); overflow-wrap: anywhere; }
.finance-state time { white-space: nowrap; color: var(--console-muted); font-variant-numeric: tabular-nums; }
.finance-changed { animation: finance-change 1s ease-out; }
.finance-row[data-collecting-result] .finance-state-label::before { box-shadow: 0 0 5px currentColor; }
@keyframes finance-change { from { color: white; background: #217180; } to { color: inherit; background: transparent; } }
@media (prefers-reduced-motion: reduce) { .finance-changed { animation: none; text-decoration: underline; } }
.finance-columns, .finance-row {
  display: grid;
  grid-template-columns: minmax(68px, .78fr) repeat(3, minmax(54px, 1fr)) minmax(106px, 1.12fr);
  align-items: baseline;
  gap: 3px 9px;
  padding-inline: 8px 5px;
}
.finance-columns { color: var(--console-muted); font-size: 11px; }
.finance-row {
  width: 100%;
  border: 0;
  border-top: 1px solid #29445670;
  padding-block: 4px;
  color: var(--console-ink);
  background: none;
  font: inherit;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}
.finance-row:first-of-type { margin-top: 2px; }
.finance-row:nth-of-type(even) { background: #75daff07; }
.finance-row[aria-pressed="true"] { background: #75daff16; }
.finance-row:is(:hover, :focus-visible) { background: #75daff22; }
.finance-row[data-drawer-selected] { background: var(--console-selection-bg); box-shadow: inset 3px 0 var(--console-selection); }
.finance-row > strong, .finance-reading { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.finance-row[data-drawer-selected] > strong { color: var(--console-ink); font-weight: 700; }
.finance-row:focus-visible { outline: 2px solid var(--console-cyan); outline-offset: -2px; }
.finance-amount-heading, .finance-amount { text-align: right; }
.finance-amount { min-width: 0; font-variant-numeric: tabular-nums; }
.finance-reading { display: block; }
.finance-amount-label { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
.finance-last-valid { display: block; margin-top: 1px; color: var(--console-amber); font-size: 10px; }
.finance-state { display: flex; min-width: 0; flex-wrap: wrap; gap: 2px 6px; align-items: baseline; color: var(--console-muted); font-size: 11px; }
.finance-state-label { white-space: nowrap; }
.finance-state-label::before { content: ""; display: inline-block; width: 5px; height: 5px; margin: 0 5px 1px 0; border-radius: 50%; background: currentColor; }
.finance-state-ok { color: #a6e6dc; }
.finance-state-warn { color: var(--console-amber); }
.finance-state-error, .finance-state-auth_expired { color: #ff918e; }

@container finance-summary (max-width: 470px) {
  .finance-columns { display: none; }
  .finance-row { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 5px 9px; padding-block: 6px; }
  .finance-row .finance-state { grid-area: 1 / 2 / 2 / 4; justify-content: end; }
  .finance-amount-label { display: block; position: static; width: auto; height: auto; color: var(--console-muted); font-size: 11px; clip-path: none; }
}

@container finance-summary (max-width: 255px) {
  .finance-row { grid-template-columns: minmax(0, 1fr); }
  .finance-row .finance-state { grid-area: 2 / 1; justify-content: start; }
  .finance-amount { display: grid; grid-template-columns: minmax(0, .9fr) minmax(0, 1fr); column-gap: 5px; align-items: baseline; }
  .finance-amount-label { text-align: left; }
  .finance-last-valid { grid-column: 2; }
}
</style>
