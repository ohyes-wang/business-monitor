<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, useId } from "vue";
import { fetchPriceCatalog } from "./api";
import PriceHistory from "./PriceHistory.vue";
import type { PriceCatalog, PriceOverviewGroup, PriceOverviewPlan } from "./types";

const props = defineProps<{ moduleId: string; moduleName: string; view: string }>();
const emit = defineEmits<{ close: [] }>();
const dialog = ref<HTMLDialogElement | null>(null);
const headingId = useId();
const catalog = ref<PriceCatalog>();
const tab = ref(props.view === "history" ? "history" : "quotes");
const groupId = ref("");
const busy = ref<"read" | "collect">();
const error = ref("");
let request: AbortController | undefined;

const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const periodOrder = new Map([
  ["1天", 0], ["日卡", 0], ["7天", 1], ["1周", 1], ["周卡", 1],
  ["30天", 2], ["1个月", 2], ["月卡", 2], ["90天", 3], ["3个月", 3], ["季卡", 3],
  ["180天", 4], ["半年", 4], ["6个月", 4], ["半年卡", 4], ["360天", 5], ["1年", 5], ["年卡", 5],
]);

const baselineGroups = computed(() => catalog.value?.baseline?.groups ?? []);
const latestGroups = computed(() => catalog.value?.latest.groups ?? []);
const groups = computed(() => [...new Map(
  [...baselineGroups.value, ...latestGroups.value].map((group) => [group.id, group]),
).values()]);
const selected = computed(() => groups.value.find(({ id }) => id === groupId.value) ?? groups.value[0]);
const baseline = computed(() => baselineGroups.value.find(({ id }) => id === selected.value?.id));
const latest = computed(() => latestGroups.value.find(({ id }) => id === selected.value?.id));
const baselinePlans = computed(() => new Map(baseline.value?.plans.map((plan) => [plan.key, plan])));
const latestPlans = computed(() => new Map(latest.value?.plans.map((plan) => [plan.key, plan])));
const roles = computed(() => [...new Map(
  [...(baseline.value?.roles ?? []), ...(latest.value?.roles ?? [])].map((role) => [role.key, role]),
).values()]);
const groupLabels = computed(() => Object.fromEntries(groups.value.map(({ id, label }) => [id, label])));
const historyRoles = computed(() => [...new Map(groups.value.flatMap(({ roles }) => roles.map((role) => [role.key, role]))).values()]);

function periodRank(label: string): number {
  return periodOrder.get(label.replace(/\s+/g, "")) ?? periodOrder.size;
}

const periods = computed(() => [...new Map(
  [...baselinePlans.value.values(), ...latestPlans.value.values()].flatMap(({ periods }) =>
    periods.map((period) => [period.key, period])),
).values()].sort((left, right) => periodRank(left.label) - periodRank(right.label)));

function periodMap(plan: PriceOverviewPlan | undefined) {
  return new Map(plan?.periods.map((period) => [period.key, period.prices]));
}

const plans = computed(() => [...new Map([...baselinePlans.value, ...latestPlans.value])].map(([key, plan], _, entries) => ({
  key,
  name: plan.name,
  series: plan.series,
  showId: entries.some(([otherKey, other]) => otherKey !== key && other.name === plan.name && other.series === plan.series),
  id: plan.id,
  baseline: periodMap(baselinePlans.value.get(key)),
  latest: periodMap(latestPlans.value.get(key)),
})));

const collectedAt = computed(() => {
  const timestamp = latest.value?.collected_at;
  return timestamp != null && Number.isFinite(new Date(timestamp * 1000).getTime())
    ? timeFormat.format(new Date(timestamp * 1000)) : null;
});
const saved = computed(() => catalog.value?.latest.collected_at != null);
const legacyError = "当前后端版本尚未加载套餐价格功能，重开大屏后可使用。";

function notice(group: PriceOverviewGroup | undefined): string {
  if (group?.status === "previous_valid") return `本次未取得 ${group.label} 原站报价，显示上次有效报价。`;
  if (group?.status === "unavailable") return `暂未取得 ${group.label} 原站报价。`;
  return "";
}

function errorMessage(failure: unknown): string {
  const status = failure instanceof Error ? /^HTTP (\d+):/.exec(failure.message)?.[1] : undefined;
  if (status === "404" || status === "405") return legacyError;
  if (status === "403") return "登录态不可用，请重新登录或更新凭据。";
  if (status === "409") return "套餐价格正在采集，请稍后查看。";
  if (status === "422") return "原站未找到配置的推广来源，请核对站点配置。";
  if (status === "503") return "采价记录暂时无法读写，请稍后重试。";
  return busy.value === "collect" ? "原站报价暂时无法读取，请稍后重试。" : "暂时无法读取套餐价格，请稍后重试。";
}

async function load(collect = false, first = false) {
  request?.abort();
  const active = new AbortController();
  request = active;
  busy.value = collect ? "collect" : "read";
  error.value = "";
  try {
    const next = await fetchPriceCatalog(props.moduleId, active.signal, collect);
    if (request !== active) return;
    catalog.value = next;
    if (first && next.latest.collected_at === null) {
      busy.value = "collect";
      const captured = await fetchPriceCatalog(props.moduleId, active.signal, true);
      if (request === active) catalog.value = captured;
    }
  } catch (failure) {
    if (request === active) error.value = errorMessage(failure);
  } finally {
    if (request === active) {
      request = undefined;
      busy.value = undefined;
    }
  }
}

function close() {
  dialog.value?.close();
  emit("close");
}

onMounted(() => {
  dialog.value?.showModal();
  void load(false, props.view === "collect");
});
onBeforeUnmount(() => {
  request?.abort();
  request = undefined;
  dialog.value?.close();
});
</script>

<template>
  <dialog ref="dialog" class="console-modal sk5-review-dialog" :aria-labelledby="headingId"
    @cancel.stop.prevent="close" @keydown.esc.stop.prevent="close">
    <header class="sk5-review-header">
      <h3 :id="headingId">{{ moduleName }} · 套餐价格</h3>
      <button type="button" class="btn btn-secondary" autofocus @click="close">关闭</button>
    </header>
    <div class="sk5-review-toolbar">
      <div class="price-products" role="group" aria-label="价格视图">
        <button type="button" :aria-pressed="tab === 'quotes'" @click="tab = 'quotes'">当前报价</button>
        <button type="button" :aria-pressed="tab === 'history'" @click="tab = 'history'">变动记录</button>
      </div>
      <div v-if="tab === 'quotes' && groups.length > 1" class="price-products" role="group" aria-label="套餐分类">
        <button v-for="group in groups" :key="group.id" type="button" :aria-pressed="selected?.id === group.id"
          @click="groupId = group.id">{{ group.label }}</button>
      </div>
      <button v-if="tab === 'quotes' && catalog" type="button" class="btn btn-secondary" :disabled="!!busy"
        @click="load(true)">{{ busy === "collect" ? "采集中…" : saved ? "重新采集" : "采集价格" }}</button>
      <button v-else-if="tab === 'quotes' && error && error !== legacyError" type="button" class="btn btn-secondary"
        @click="load()">重新读取</button>
    </div>
    <p v-if="error" class="sk5-review-notice is-error" role="alert">{{ error }}</p>
    <template v-if="tab === 'quotes'">
      <div class="price-legend">
        <p v-if="selected"><span class="price-baseline">开发基线</span><span class="price-slash"> / </span><strong>最新报价</strong></p>
        <p v-if="baseline && catalog?.baseline">
          基线 {{ catalog.baseline.captured_on }}<span v-if="baseline.rate != null"> · 系数 ×{{ baseline.rate }}</span>
        </p>
        <p v-if="catalog && !baseline">暂无开发基线</p>
        <p v-if="catalog?.promotion_name">推广名称 {{ catalog.promotion_name }}</p>
        <p v-if="busy" role="status">{{ busy === "collect" ? "正在采集原站价格…" : "正在读取已保存报价…" }}</p>
        <p v-else-if="collectedAt">
          {{ latest?.status === "previous_valid" || error ? "上次有效采集" : "最新采集" }} {{ collectedAt }}
          <span v-if="baseline?.rate != null || latest?.rate != null"> · 系数 {{ latest?.rate != null ? `×${latest.rate}` : "—" }}</span>
        </p>
      </div>
      <p v-if="notice(latest)" class="sk5-review-notice" role="status">{{ notice(latest) }}</p>
      <div v-if="selected && periods.length && roles.length" class="sk5-review-table-wrap" tabindex="0" role="region"
        :aria-label="`${selected.label} 周期报价，开发基线 / 最新报价`">
        <table class="sk5-review-table" :style="{ '--period-count': periods.length }">
          <colgroup><col class="price-plan-col"><col class="price-type-col"></colgroup>
          <thead>
            <tr>
              <th scope="col" class="price-plan">套餐</th>
              <th scope="col" class="price-type">报价</th>
              <th v-for="period in periods" :key="period.key" scope="col" class="price-period">{{ period.label }}</th>
            </tr>
          </thead>
          <tbody v-for="plan in plans" :key="plan.key">
            <tr v-for="(role, index) in roles" :key="role.key">
              <th v-if="index === 0" scope="rowgroup" :rowspan="roles.length" class="price-plan">
                {{ plan.name }}<small v-if="plan.series || (plan.showId && plan.id)" class="price-detail">
                  {{ [plan.series, plan.showId ? plan.id : null].filter(Boolean).join(" · ") }}
                </small>
              </th>
              <th scope="row" class="price-type">{{ role.label }}<small v-if="role.unit" class="price-detail">{{ role.unit }}</small></th>
              <td v-for="period in periods" :key="period.key" class="price-pair">
                <span class="price-baseline">{{ plan.baseline.get(period.key)?.[role.key]?.value ?? "—" }}</span>
                <span class="price-slash"> / </span>
                <strong>{{ plan.latest.get(period.key)?.[role.key]?.value ?? "—" }}</strong>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else-if="catalog && !busy && !notice(latest)" class="sk5-review-notice" role="status">暂无可展示的报价。</p>
    </template>
    <PriceHistory v-else :module-id="moduleId" :price-types="historyRoles" :group-labels="groupLabels" />
  </dialog>
</template>

<style scoped src="./priceDialog.css"></style>
