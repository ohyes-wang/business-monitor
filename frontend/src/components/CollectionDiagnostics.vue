<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import type { CollectionResult, Incident, ModuleSnapshot, ModuleStatus } from "../types/contract";

const props = defineProps<{ module: ModuleSnapshot; incident?: Incident | null; activeAttempt?: number }>();
const statusLabels: Record<CollectionResult, { text: string; tone: ModuleStatus }> = {
  success: { text: "采集成功", tone: "ok" },
  business_warning: { text: "业务预警", tone: "warn" },
  check_warning: { text: "检查预警", tone: "warn" },
  partial_failure: { text: "部分检查失败", tone: "warn" },
  collection_failed: { text: "采集失败", tone: "error" },
  auth_expired: { text: "凭证失效", tone: "auth_expired" },
  stale: { text: "数据陈旧", tone: "stale" },
};
const fallbackLabels: Record<ModuleStatus, string> = {
  ok: "正常", warn: "预警", error: "故障", auth_expired: "凭证失效", stale: "数据陈旧",
};
const formatDate = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const formatSeconds = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const heading = ref<HTMLHeadingElement | null>(null);
const locallyStale = ref(false);
const collection = computed(() => props.module.detail.collection);
const inProgress = computed(() => props.activeAttempt !== undefined || !!collection.value?.in_progress);
const paused = computed(() => collection.value?.paused ?? (props.module.status === "auth_expired"));
const relatedIncident = computed(() => props.incident?.module_id === props.module.module_id ? props.incident : null);

function validTimestamp(value: number | null | undefined): value is number {
  return typeof value === "number" && value > 0 && Number.isFinite(new Date(value * 1000).getTime());
}

const staleAfter = computed(() => paused.value ? null : collection.value?.stale_after_at);
watch(staleAfter, (deadline, _, onCleanup) => {
  locallyStale.value = false;
  if (!validTimestamp(deadline)) return;
  let timer: number | undefined;
  const refresh = () => {
    const remaining = deadline * 1000 - Date.now();
    if (remaining <= 0) locallyStale.value = true;
    else timer = window.setTimeout(refresh, Math.min(remaining, 2_147_483_647));
  };
  refresh();
  onCleanup(() => window.clearTimeout(timer));
}, { immediate: true });

watch(() => relatedIncident.value?.id, async (id) => {
  if (id == null) return;
  await nextTick();
  if (relatedIncident.value?.id === id) heading.value?.focus();
}, { immediate: true });

const result = computed(() => {
  if (props.module.status === "stale" || locallyStale.value) return "stale";
  return collection.value?.result;
});
const status = computed(() => result.value ? statusLabels[result.value] : {
  text: fallbackLabels[props.module.status], tone: props.module.status,
});
const successfulWithWarning = computed(() => result.value === "business_warning" || result.value === "check_warning");
const reasonLabel = computed(() => {
  if (successfulWithWarning.value || (!collection.value && props.module.status === "warn")) return "预警原因";
  if (result.value === "stale") return "陈旧原因";
  return "失败原因";
});
const reason = computed(() => {
  if (result.value === "stale" && collection.value?.result !== "stale") {
    return `数据已超过 ${props.module.poll_interval_sec * 2} 秒未更新`;
  }
  return collection.value?.reason || (!collection.value ? props.module.summary.alert_msg : null);
});

const timeFields = computed(() => [
  { key: "last_attempt_at", label: "最近尝试", value: props.activeAttempt ?? collection.value?.last_attempt_at },
  { key: "last_success_at", label: "上次成功", value: collection.value?.last_success_at },
  { key: "next_poll_at", label: "下次采集",
    value: paused.value || inProgress.value ? null : collection.value?.next_poll_at,
    placeholder: paused.value ? "已暂停" : inProgress.value ? "采集中" : "—" },
]);
const durationText = computed(() => {
  if (inProgress.value) return "—";
  const milliseconds = collection.value?.duration_ms;
  if (typeof milliseconds !== "number" || !Number.isFinite(milliseconds) || milliseconds < 0) return "—";
  return milliseconds < 1000 ? `${Math.round(milliseconds)} 毫秒` : `${formatSeconds.format(milliseconds / 1000)} 秒`;
});
</script>

<template>
  <section class="drawer-section collection-diagnostics" aria-labelledby="collection-diagnostics-heading" :data-collection-result="result || 'unavailable'">
    <div class="collection-diagnostics-top">
      <h4 id="collection-diagnostics-heading" ref="heading" tabindex="-1">采集诊断</h4>
      <span class="status-pill" :class="`pill-${status.tone}`">{{ status.text }}</span>
      <span v-if="inProgress" class="collection-caption">采集中</span>
      <span v-else-if="collection?.restored" class="collection-caption">上次保存的快照</span>
      <span v-else-if="successfulWithWarning && !inProgress" class="collection-caption">本轮采集成功</span>
    </div>

    <p v-if="!collection" class="collection-caption collection-unavailable">暂无采集诊断</p>
    <dl class="collection-readings">
      <div v-for="reading in timeFields" :key="reading.key" :data-collection-field="reading.key">
        <dt>{{ reading.label }}</dt>
        <dd>
          <time v-if="validTimestamp(reading.value)" :datetime="new Date(reading.value * 1000).toISOString()">{{ formatDate.format(reading.value * 1000) }}</time>
          <template v-else>{{ reading.placeholder || "—" }}</template>
        </dd>
      </div>
      <div data-collection-field="duration_ms">
        <dt>耗时</dt>
        <dd>{{ durationText }}</dd>
      </div>
    </dl>

    <div v-if="collection?.persistence_error" class="collection-reason">
      <span>本地保存异常</span>
      <p>{{ collection.persistence_error }}</p>
    </div>
    <p v-if="paused && status.tone === 'auth_expired'" class="collection-caption">更新凭证后继续采集</p>
    <details v-if="reason && module.summary.alert_dismissed" class="collection-reason">
      <summary>查看{{ reasonLabel }}</summary>
      <p>{{ reason }}</p>
    </details>
    <div v-else-if="reason" class="collection-reason">
      <span>{{ reasonLabel }}</span>
      <p>{{ reason }}</p>
    </div>
    <div v-if="$slots.actions" class="collection-actions"><slot name="actions" /></div>

    <div v-if="relatedIncident" class="collection-diagnostics-event" :data-incident-id="relatedIncident.id">
      <div>
        <strong>关联事件</strong><span>{{ relatedIncident.resolved_at == null ? "进行中" : "已恢复" }}</span>
      </div>
      <p>{{ relatedIncident.message }}</p>
      <span v-if="validTimestamp(relatedIncident.resolved_at ?? relatedIncident.last_seen_at)" class="collection-caption">
        {{ relatedIncident.resolved_at == null ? "最近出现" : "恢复时间" }} {{ formatDate.format((relatedIncident.resolved_at ?? relatedIncident.last_seen_at) * 1000) }}
      </span>
    </div>
  </section>
</template>

<style scoped>
.collection-diagnostics { padding-block: 3px 11px; border-bottom: 1px solid var(--console-line, #294759); }
.collection-diagnostics-top { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 8px; }
.collection-diagnostics h4 { margin: 0; color: var(--text-main); font-size: 14px; font-weight: 650; }
.collection-diagnostics h4:focus-visible { outline: 1px solid var(--console-cyan, #75daff); outline-offset: 3px; border-radius: 1px; }
.collection-readings { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 13px; margin: 10px 0; }
.collection-readings div { padding: 5px 0 5px 8px; border-left: 2px solid var(--console-line, #294759); }
.collection-caption, .collection-readings dt, .collection-reason > span, .collection-reason summary { font-size: 11px; color: var(--console-muted, #a8bccd); }
.collection-readings dd { margin: 4px 0 0; font-size: 13px; color: var(--text-main); font-variant-numeric: tabular-nums; }
.collection-unavailable { margin-top: 7px; }
.collection-reason { margin-top: 7px; overflow-wrap: anywhere; }
.collection-reason p, .collection-diagnostics-event p { margin: 3px 0 0; color: var(--text-main); font-size: 12px; line-height: 1.5; }
.collection-reason summary { margin: 0; }
.collection-actions { margin-top: 6px; }
.collection-diagnostics-event { margin-top: 10px; padding: 8px 10px; border-left: 2px solid #6897b1; background: #102c3c80; overflow-wrap: anywhere; }
.collection-diagnostics-event div { display: flex; flex-wrap: wrap; align-items: center; gap: 5px 8px; font-size: 11px; color: var(--console-muted, #a8bccd); }
.collection-diagnostics-event strong { color: var(--text-main); }
.collection-diagnostics-event .collection-caption { display: block; margin-top: 3px; }
</style>
