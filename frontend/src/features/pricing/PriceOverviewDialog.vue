<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, useId, watch } from "vue";
import { fetchPriceOverview } from "./api";
import type {
  PriceOverview, PriceOverviewCategory, PriceOverviewGroup, PriceOverviewModule, PriceOverviewPeriod, PriceOverviewPlan,
} from "./types";

const props = defineProps<{ visible: boolean; inspectableModules: string[] }>();
const emit = defineEmits<{ close: []; "open-module": [moduleId: string, view: string] }>();
const dialog = ref<HTMLDialogElement | null>(null);
const headingId = useId();
const overview = ref<PriceOverview>();
const category = ref<PriceOverviewCategory | "all">("all");
const periodFilter = ref("");
const planFilter = ref("");
const loading = ref(false);
const error = ref("");
let request: AbortController | undefined;

interface Entry {
  moduleId: string;
  group: PriceOverviewGroup;
  plan: PriceOverviewPlan;
  period: PriceOverviewPeriod;
}

interface ComparisonRow {
  key: string;
  category: PriceOverviewCategory;
  period: string;
  specification: string | null;
  byModule: Map<string, Entry[]>;
}

const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const modules = computed(() => overview.value?.modules ?? []);
const categories = computed<(PriceOverviewCategory | "all")[]>(() => {
  const other = modules.value.some((module) =>
    module.groups.some((group) => group.plans.some((plan) => (plan.category ?? group.category) === "other")));
  return other ? ["all", "SK5", "L2TP", "other"] : ["all", "SK5", "L2TP"];
});
const entries = computed(() => modules.value.flatMap((module) => module.groups.flatMap((group) =>
  group.plans.filter((plan) => category.value === "all" || (plan.category ?? group.category) === category.value).flatMap((plan) =>
    plan.periods.map((period): Entry => ({ moduleId: module.module_id, group, plan, period }))))));
const periods = computed(() => [...new Map(entries.value.map(({ period }) => [periodKey(period), period.label]))]);
const visibleRows = computed(() => {
  const rows = new Map<string, ComparisonRow>();
  const query = normalize(planFilter.value);
  for (const entry of entries.value) {
    const { plan, period, moduleId, group } = entry;
    const protocol = plan.category ?? group.category;
    const officialPeriod = periodKey(period);
    if (periodFilter.value && officialPeriod !== periodFilter.value) continue;
    if (query && !normalize([plan.name, plan.series, plan.id, group.label].filter(Boolean).join(" ")).includes(query)) continue;
    const key = JSON.stringify([protocol, officialPeriod, plan.comparison_key]);
    const row = rows.get(key) ?? {
      key, category: protocol, period: period.label, specification: plan.comparison_key ? plan.name : null,
      byModule: new Map<string, Entry[]>(),
    };
    const siteEntries = row.byModule.get(moduleId) ?? [];
    siteEntries.push(entry);
    row.byModule.set(moduleId, siteEntries);
    rows.set(key, row);
  }
  return [...rows.values()];
});

watch(category, () => { periodFilter.value = ""; });
watch(periods, (options) => {
  if (periodFilter.value && !options.some(([key]) => key === periodFilter.value)) periodFilter.value = "";
});
watch(categories, (options) => {
  if (!options.includes(category.value)) category.value = "all";
});

function normalize(text: string): string {
  return text.normalize("NFKC").trim().toLowerCase();
}

function periodKey(period: PriceOverviewPeriod): string {
  return period.key.replace(/^(\d+)\s*天$/u, "$1天");
}

function categoryLabel(value: PriceOverviewCategory | "all"): string {
  if (value === "all") return "全部协议";
  return value === "other" ? "其他" : value;
}

function time(seconds: number | null): string {
  const millis = (seconds ?? 0) * 1000;
  return millis > 0 && Number.isFinite(new Date(millis).getTime()) ? timeFormat.format(millis) : "—";
}

function partialGroups(module: PriceOverviewModule): PriceOverviewGroup[] {
  return module.groups.filter(({ category: groupCategory, status }) =>
    (category.value === "all" || groupCategory === category.value) && status !== "current");
}

function cancelRequest() {
  request?.abort();
  request = undefined;
  loading.value = false;
}

async function load() {
  cancelRequest();
  const active = new AbortController();
  request = active;
  loading.value = true;
  error.value = "";
  try {
    const next = await fetchPriceOverview(active.signal);
    if (request === active) overview.value = next;
  } catch (failure) {
    if (request !== active) return;
    error.value = failure instanceof Error && /^HTTP 404:/.test(failure.message)
      ? "当前后端版本尚未加载价格总览，重开大屏后可使用。"
      : "暂时无法读取价格总览，请稍后重试。";
  } finally {
    if (request === active) {
      request = undefined;
      loading.value = false;
    }
  }
}

function syncVisibility(visible: boolean) {
  if (visible && dialog.value && !dialog.value.open) {
    dialog.value.showModal();
    void load();
  } else if (!visible) {
    cancelRequest();
    dialog.value?.close();
  }
}

function close() {
  syncVisibility(false);
  emit("close");
}

function openHistory(moduleId: string) {
  syncVisibility(false);
  emit("open-module", moduleId, "history");
}

watch(() => props.visible, syncVisibility, { flush: "post" });
onMounted(() => syncVisibility(props.visible));
onBeforeUnmount(() => {
  cancelRequest();
  dialog.value?.close();
});
</script>

<template>
  <dialog ref="dialog" class="console-modal price-overview" :aria-labelledby="headingId"
    @cancel.stop.prevent="close" @keydown.esc.stop.prevent="close">
    <header class="overview-header">
      <h2 :id="headingId">价格总览</h2>
      <button type="button" class="btn btn-secondary" autofocus @click="close">关闭</button>
    </header>
    <div class="overview-filters">
      <label>协议
        <select v-model="category">
          <option v-for="item in categories" :key="item" :value="item">{{ categoryLabel(item) }}</option>
        </select>
      </label>
      <label>套餐
        <input v-model="planFilter" type="search" placeholder="套餐或分区">
      </label>
      <label>官方周期
        <select v-model="periodFilter">
          <option value="">全部周期</option>
          <option v-for="[key, label] in periods" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <button type="button" class="btn btn-secondary" :disabled="loading" @click="load">刷新总览</button>
    </div>
    <p v-if="error" class="overview-status overview-error" role="alert">{{ error }}</p>
    <p v-if="loading" class="overview-status" role="status">正在读取已保存报价…</p>
    <div v-if="modules.length" class="overview-scroll" role="region" aria-label="各站套餐价格" tabindex="0" :aria-busy="loading">
      <table class="overview-table" :style="{ '--module-count': modules.length }">
        <colgroup><col class="overview-period-col"></colgroup>
        <thead>
          <tr>
            <th scope="col" class="overview-period">周期 / 规格</th>
            <th v-for="module in modules" :key="module.module_id" scope="col" class="overview-site">
              <button type="button" class="overview-site-link" :disabled="!inspectableModules.includes(module.module_id)"
                :aria-label="`查看${module.name}变动记录`" @click="openHistory(module.module_id)">{{ module.name }}</button>
              <small v-if="module.read_status === 'read_error'" class="overview-stale">报价记录读取失败</small>
              <small v-else-if="module.collected_at !== null">已保存报价 · {{ time(module.collected_at) }}</small>
              <small v-else>尚未采价</small>
              <small v-if="module.last_change">最近变动 {{ time(module.last_change.collected_at) }}</small>
              <small v-for="group in partialGroups(module)" :key="group.id" class="overview-stale">
                {{ group.label }} {{ group.status === "previous_valid" ? `上次有效 ${time(group.collected_at)}` : "暂未取得报价" }}
              </small>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in visibleRows" :key="row.key">
            <th scope="row" class="overview-period">
              <strong>{{ row.period }}</strong>
              <small>{{ categoryLabel(row.category) }} · {{ row.specification ?? "各站独立规格" }}</small>
            </th>
            <td v-for="module in modules" :key="module.module_id" class="overview-cell">
              <small v-if="!row.byModule.has(module.module_id)" class="overview-empty">
                {{ module.collected_at === null && module.read_status !== "read_error" ? "尚未采价" : "—" }}
              </small>
              <div v-for="entry in row.byModule.get(module.module_id)" :key="`${entry.group.id}:${entry.plan.key}`" class="overview-plan">
                <strong>{{ entry.plan.name }}</strong>
                <small>{{ [entry.group.label, entry.plan.series].filter(Boolean).join(" · ") }}</small>
                <small v-if="entry.group.status === 'previous_valid'" class="overview-stale">
                  上次有效 {{ time(entry.group.collected_at) }}
                </small>
                <small v-else-if="entry.group.collected_at !== module.collected_at">采集 {{ time(entry.group.collected_at) }}</small>
                <dl class="overview-amounts">
                  <div v-for="role in entry.group.roles" :key="role.key">
                    <dt>{{ role.label }}<small v-if="role.unit"> {{ role.unit }}</small></dt>
                    <dd>
                      <strong>{{ entry.period.prices[role.key]?.value ?? "—" }}</strong>
                      <small v-if="entry.period.prices[role.key]?.last_change" class="overview-delta"
                        :title="`变动时间 ${time(entry.period.prices[role.key]?.last_change?.collected_at ?? null)}`">
                        {{ entry.period.prices[role.key]?.last_change?.before ?? "—" }} → {{ entry.period.prices[role.key]?.last_change?.after ?? "—" }}
                      </small>
                    </dd>
                  </div>
                </dl>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-if="!visibleRows.length && !loading && modules.some((site) => site.read_status !== 'read_error')" class="overview-status" role="status">
        {{ modules.some((module) => module.collected_at !== null) ? "当前筛选下暂无已保存报价。" : "当前站点暂无已保存报价。" }}
      </p>
    </div>
    <p v-else-if="overview && !loading" class="overview-status" role="status">暂无支持价格总览的站点。</p>
  </dialog>
</template>

<style scoped>
.price-overview { width: min(1360px, calc(100vw - 16px)); max-height: min(86vh, 860px); padding: 0; border-radius: 9px; overflow: hidden; }
.price-overview[open] { display: flex; flex-direction: column; }
.overview-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 14px; border-bottom: 1px solid var(--console-line); }
.overview-header h2 { margin: 0; font-size: 16px; }
.overview-filters { display: flex; flex-wrap: wrap; align-items: end; gap: 8px 12px; padding: 10px 14px; }
.overview-filters label { display: grid; gap: 4px; min-width: 0; font-size: 12px; }
.overview-filters :is(select, input) { min-width: 0; height: 32px; padding: 4px 7px; border: 1px solid var(--console-modal-border); border-radius: 4px; background: var(--console-drawer); color: var(--console-ink); font: inherit; }
.overview-status { margin: 0; padding: 8px 14px 12px; color: var(--console-muted); font-size: 12px; }
.overview-error { color: var(--console-danger); }
.overview-scroll { min-height: 0; overflow: auto; overscroll-behavior: contain; scrollbar-width: thin; scrollbar-color: var(--console-scroll) transparent; }
.overview-table { width: 100%; min-width: calc(105px + var(--module-count) * 164px); border-spacing: 0; table-layout: fixed; text-align: left; font-size: 12px; }
.overview-table thead { position: sticky; top: 0; z-index: 2; background: var(--console-drawer); }
.overview-table :is(th, td) { padding: 8px; border-bottom: 1px solid var(--console-line); vertical-align: top; overflow-wrap: anywhere; }
.overview-period-col { width: 105px; }
.overview-period { position: sticky; left: 0; z-index: 1; background: var(--console-drawer); }
.overview-site { border-left: 1px solid var(--console-line); }
.overview-site-link { border: 0; padding: 0; background: none; color: var(--console-cyan); font: inherit; font-weight: 600; cursor: pointer; text-align: left; }
.overview-site-link:disabled { color: var(--console-muted); cursor: default; }
.overview-table small { display: block; margin-top: 3px; color: var(--console-muted); font-size: 11px; font-weight: 400; }
.overview-table .overview-stale { color: var(--console-warning); }
.overview-cell { border-left: 1px solid var(--console-line); }
.overview-plan + .overview-plan { margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--console-line); }
.overview-amounts { margin: 5px 0 0; }
.overview-amounts > div { display: flex; justify-content: space-between; align-items: baseline; gap: 5px; padding-block: 2px; }
.overview-amounts dt { min-width: 0; color: var(--console-muted); }
.overview-amounts dd { margin: 0; text-align: right; font-variant-numeric: tabular-nums; }
.overview-amounts .overview-delta { color: var(--console-warning); }
@media (max-width: 500px) {
  .overview-header, .overview-filters, .overview-status { padding-inline: 9px; }
  .overview-filters input { width: min(126px, 34vw); }
  .overview-table :is(th, td) { padding-inline: 6px; }
}
</style>
