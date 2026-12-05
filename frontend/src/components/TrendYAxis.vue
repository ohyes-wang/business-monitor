<script setup lang="ts">
import type { TrendTick } from "../services/trendValues";

defineProps<{ ticks: TrendTick[]; top: number; bottom: number }>();
</script>

<template>
  <div v-if="ticks.length" class="trend-y-axis" aria-hidden="true">
    <span
      v-for="tick in ticks"
      :key="tick.ratio"
      class="trend-y-tick"
      :title="tick.label"
      :style="{ top: `${top + (bottom - top) * tick.ratio}%` }"
    >{{ tick.label }}</span>
  </div>
</template>

<style scoped>
.trend-y-axis {
  grid-area: 1 / 1;
  display: grid;
  max-width: 120px;
  color: #92adbf;
  font-size: 10px;
  font-variant-numeric: tabular-nums;
  text-align: end;
}
.trend-y-tick {
  position: relative;
  grid-area: 1 / 1;
  align-self: start;
  transform: translateY(-50%);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
