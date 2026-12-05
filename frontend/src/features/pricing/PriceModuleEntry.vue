<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted } from "vue";
import type { ModuleSnapshot } from "../../types/contract";
import { fetchPriceCatalog, hasSavedPriceCatalog } from "./api";

const props = defineProps<{ module: ModuleSnapshot }>();
const emit = defineEmits<{ open: [view: string] }>();
const collectFirst = computed(() => hasSavedPriceCatalog(props.module.module_id) === false);
const request = new AbortController();

onMounted(() => {
  if (props.module.detail.features?.includes("pricing") && hasSavedPriceCatalog(props.module.module_id) === undefined) {
    void fetchPriceCatalog(props.module.module_id, request.signal).catch(() => undefined);
  }
});
onBeforeUnmount(() => request.abort());
</script>

<template>
  <section class="sk5-review" aria-label="套餐价格">
    <h4>套餐价格</h4>
    <button type="button" class="btn btn-secondary" aria-haspopup="dialog"
      @click="emit('open', collectFirst ? 'collect' : 'quotes')">{{ collectFirst ? "采集价格" : "查看价格" }}</button>
  </section>
</template>

<style scoped>
.sk5-review { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; min-width: 0; }
.sk5-review h4 { margin: 0; font-size: 13px; }
.sk5-review > .btn { flex: none; font-size: 12px; }
</style>
