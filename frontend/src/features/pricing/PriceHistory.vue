<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from "vue";
import { fetchPriceHistory } from "./api";
import type { PriceChangeKind, PriceHistoryChange, PriceHistoryRecord, PriceRole } from "./types";

const props = defineProps<{
  moduleId: string;
  priceTypes: readonly { key: PriceRole; label: string }[];
  groupLabels: Record<string, string>;
}>();

const labels: Record<PriceChangeKind, string> = {
  price_changed: "价格变动",
  price_missing: "报价缺失",
  price_available: "报价可用",
  plan_added: "新增套餐",
  plan_missing: "套餐缺失",
  plan_changed: "套餐信息变动",
  period_added: "新增周期",
  period_missing: "周期缺失",
};
const defaultRoleLabels: Record<PriceRole, string> = { cost: "成本价", original: "原价", quote: "推广价" };
const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

const changedOnly = ref(false);
const records = ref<PriceHistoryRecord[]>([]);
const nextBeforeId = ref<number | null>(null);
const loading = ref(false);
const failed = ref(false);
let request: AbortController | undefined;

function collectedAt(seconds: number): string {
  const time = new Date(seconds * 1000);
  return Number.isFinite(time.getTime()) ? timeFormat.format(time) : "—";
}

function describe(change: PriceHistoryChange): string {
  const role = change.price_role;
  const roleLabel = role && (props.priceTypes.find(({ key }) => key === role)?.label ?? defaultRoleLabels[role]);
  const plan = change.plan_id ? `${change.plan_name} · #${change.plan_id}` : change.plan_name;
  return [change.product_label, plan, change.period, roleLabel].filter(Boolean).join(" · ");
}

function unavailableGroups(record: PriceHistoryRecord): string {
  return [...new Set(record.unavailable_group_ids.map((id) => props.groupLabels[id] ?? id.toUpperCase()))].join("、");
}

async function load(beforeId: number | null = null) {
  request?.abort();
  const active = new AbortController();
  request = active;
  loading.value = true;
  failed.value = false;
  try {
    const page = await fetchPriceHistory(props.moduleId, changedOnly.value, beforeId, active.signal);
    if (request !== active) return;
    records.value = beforeId === null ? page.records : [...records.value, ...page.records];
    nextBeforeId.value = page.next_before_id;
  } catch {
    if (request === active) failed.value = true;
  } finally {
    if (request === active) {
      request = undefined;
      loading.value = false;
    }
  }
}

watch([() => props.moduleId, changedOnly], ([id, only], previous) => {
  if (id !== previous?.[0] || only !== previous?.[1]) {
    records.value = [];
    nextBeforeId.value = null;
  }
  void load();
}, { immediate: true });

onBeforeUnmount(() => {
  request?.abort();
  request = undefined;
});
</script>

<template>
  <section class="price-history" aria-label="套餐价格变动记录">
    <div class="price-history-actions">
      <label><input v-model="changedOnly" type="checkbox"> 只看变化</label>
      <button type="button" class="btn btn-secondary" :disabled="loading" @click="load()">刷新记录</button>
    </div>
    <p v-if="failed" class="price-history-status is-error" role="alert">暂时无法读取价格历史，请稍后重试。</p>
    <div class="price-history-list" tabindex="0" role="region" aria-label="采价记录列表" :aria-busy="loading">
      <p v-if="loading && !records.length" class="price-history-status" role="status">正在读取采价记录…</p>
      <p v-else-if="!failed && !records.length" class="price-history-status" role="status">
        {{ changedOnly ? "暂无变动记录。" : "暂无采价记录。" }}
      </p>
      <ol v-if="records.length">
        <li v-for="record in records" :key="record.id" class="price-history-record">
          <header>
            <time>{{ collectedAt(record.collected_at) }}</time>
            <span v-if="!record.has_previous">首次采价 · 建立对比起点</span>
            <span v-else-if="record.changes.length">{{ record.changes.length }} 项变动</span>
            <span v-else>{{ record.unavailable_group_ids.length ? "已采报价无变化" : "报价无变化" }}</span>
          </header>
          <p v-if="record.unavailable_group_ids.length" class="price-history-warning">
            本次未取得 {{ unavailableGroups(record) }} 报价。
          </p>
          <ul v-if="record.changes.length" class="price-history-changes">
            <li v-for="(change, index) in record.changes" :key="index" class="price-history-change">
              <span class="price-history-subject">{{ describe(change) }}</span>
              <span class="price-history-meta">
                <span>{{ labels[change.kind] }}</span>
                <span v-if="change.before !== null || change.after !== null" class="price-history-values">
                  <span>{{ change.before ?? "—" }}</span><span>→</span><strong>{{ change.after ?? "—" }}</strong>
                </span>
                <span v-if="change.requires_review" class="price-history-warning">待核对</span>
              </span>
            </li>
          </ul>
        </li>
      </ol>
      <button v-if="nextBeforeId !== null" type="button" class="btn btn-secondary price-history-older"
        :disabled="loading" @click="load(nextBeforeId)">{{ loading ? "正在读取…" : "加载更早记录" }}</button>
    </div>
  </section>
</template>

<style scoped>
.price-history { min-height: 0; display: flex; flex: 1; flex-direction: column; font-size: 12px; }
.price-history-actions { display: flex; gap: 8px; justify-content: space-between; align-items: center; padding: 0 14px 10px; }
.price-history-actions label { display: inline-flex; gap: 5px; align-items: center; cursor: pointer; }
.price-history-actions input { accent-color: var(--console-selection); }
.price-history-list { min-height: 0; overflow: auto; overscroll-behavior: contain; scrollbar-width: thin; scrollbar-color: var(--console-scroll) transparent; }
.price-history-list ol, .price-history-changes { list-style: none; margin: 0; padding: 0; }
.price-history-record { padding: 10px 14px; border-top: 1px solid var(--console-line); }
.price-history-record header, .price-history-meta { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 10px; }
.price-history-record header { justify-content: space-between; font-weight: 600; font-variant-numeric: tabular-nums; }
.price-history-record header span, .price-history-meta, .price-history-status { color: var(--console-muted); }
.price-history-status { margin: 0; padding: 6px 14px 12px; }
.price-history-changes { margin-top: 5px; }
.price-history-change { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 4px 12px; padding: 5px 0; }
.price-history-change + .price-history-change { border-top: 1px solid var(--console-line); }
.price-history-subject, .price-history-values { min-width: 0; overflow-wrap: anywhere; }
.price-history-values { display: inline-flex; flex-wrap: wrap; gap: 5px; color: var(--console-ink); font-variant-numeric: tabular-nums; }
.price-history-warning { color: var(--console-warning); }
.price-history-status.is-error { color: var(--console-danger); }
.price-history-older { margin: 8px 14px 12px; }
@media (max-width: 500px) {
  .price-history-actions, .price-history-record, .price-history-status { padding-inline: 9px; }
}
</style>
