<script setup lang="ts">
import { computed, ref } from "vue";
import type { Incident, IncidentWindow } from "../types/contract";

const props = defineProps<{
  timeline: IncidentWindow;
  series: { label: string; keys: string[]; color?: string }[];
}>();
const emit = defineEmits<{ select: [incident: Incident] }>();
const menu = ref<HTMLDetailsElement>();
const plot = ref<HTMLDivElement>();
const time = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
const bands = computed(() => {
  const { start_at: start, end_at: end, intervals } = props.timeline;
  const percent = (t: number) => Math.max(0, Math.min(100, (t - start) / Math.max(1, end - start) * 100));
  return intervals.flatMap(interval => {
    const { incident, metric_keys, start_at, end_at } = interval;
    if (start_at > end || (end_at != null && end_at < start)) return [];
    const matches = props.series.filter(series => series.keys.some(key => metric_keys.includes(key)));
    if (metric_keys.length && !matches.length) return [];
    const subject = metric_keys.length ? matches.map(series => series.label).join("、") : "模块异常";
    const ending = end_at == null ? "进行中" : (end_at === incident.resolved_at ? "恢复" : "指标范围变更");
    const period = `${time.format(start_at * 1000)} 起 · ${end_at == null ? ending : time.format(end_at * 1000) + " " + ending}`;
    return [{
      incident, key: `${incident.id}-${start_at}`, left: percent(start_at),
      width: percent(end_at ?? end) - percent(start_at), subject, period,
      label: `${subject} · ${period} · ${incident.message}${incident.dismissed_at != null ? " · 已关闭提示" : ""}`,
      continued: start_at < start, open: end_at == null || end_at > end, color: matches[0]?.color,
    }];
  });
});
function inspect(incident: Incident) {
  if (menu.value) menu.value.open = false;
  emit("select", incident);
}
function pickAt(event: MouseEvent) {
  const rect = plot.value?.getBoundingClientRect();
  if (!rect?.width || event.clientY < rect.top || event.clientY > rect.bottom) return;
  const pct = (event.clientX - rect.left) * 100 / rect.width;
  const hits = bands.value.filter(band => pct >= band.left && pct <= band.left + band.width);
  if (hits.length === 1) inspect(hits[0].incident);
  else if (hits.length && menu.value) menu.value.open = true;
}
defineExpose({ pickAt });
</script>

<template>
  <div v-if="bands.length" class="incident-overlay">
    <div ref="plot" class="incident-plot">
      <div v-for="band in bands" :key="band.key" class="incident-band"
        :class="{ continued: band.continued, ongoing: band.open }"
        :style="{ left: band.left + '%', width: band.width + '%' }"
        :data-chart-incident="band.incident.id" :data-incident-subject="band.subject">
        <button type="button" class="incident-bar" :aria-label="band.label" :title="band.label" @click="inspect(band.incident)"></button>
      </div>
    </div>
    <details ref="menu" class="incident-index">
      <summary>异常时段 {{ bands.length }}</summary>
      <ul>
        <li v-for="band in bands" :key="band.key">
          <button type="button" :aria-label="band.label" @click="inspect(band.incident)">
            <strong><i v-if="band.color" :style="{ background: band.color }"></i>{{ band.subject }}</strong>
            <span>{{ band.period }}{{ band.incident.dismissed_at != null ? ' · 已关闭提示' : '' }}</span>
          </button>
        </li>
      </ul>
    </details>
  </div>
</template>

<style scoped>
.incident-overlay { position: absolute; inset: 0; pointer-events: none; }
.incident-plot { position: absolute; inset: 11.6667% 2.94118% 13.3333%; overflow: hidden; }
.incident-band { position: absolute; inset-block: 0; min-width: 2px; background: #f1af5116; border-inline: 1px solid #ffc36d73; }
.incident-band.continued { border-inline-start-style: dashed; }
.incident-band.ongoing { border-inline-end-style: dashed; }
.incident-bar { position: absolute; inset: 0 0 auto; height: 9px; min-width: 4px; padding: 0; border: 0; border-radius: 0; border-top: 2px solid #edb261; background: #d49c482d; pointer-events: auto; cursor: pointer; }
.incident-bar:hover, .incident-bar:focus-visible { background: #d49c4880; }
.incident-index { position: absolute; z-index: 3; right: 3%; bottom: 14%; max-width: 96%; color: #f5c889; pointer-events: auto; background: #101d29f5; border: 1px solid #6b563c; border-radius: 4px; font-size: 11px; line-height: 1.45; }
.incident-index summary { padding: 1px 5px; cursor: pointer; }
.incident-index ul { padding: 0; margin: 0; max-height: min(170px, 17vh); overflow: auto; list-style: none; }
.incident-index button { display: grid; width: 100%; gap: 1px; padding: 4px 8px; border: 0; border-top: 1px solid #354454; background: none; color: inherit; text-align: start; cursor: pointer; }
.incident-index button:hover, .incident-index button:focus-visible { background: #253442; }
.incident-index span { color: #bccdda; }
.incident-index i { display: inline-block; width: 9px; height: 2px; margin-inline-end: 4px; vertical-align: middle; }
</style>
