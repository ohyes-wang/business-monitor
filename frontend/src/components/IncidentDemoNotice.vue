<script setup lang="ts">
const emit = defineEmits<{ dismiss: [] }>();
</script>

<template>
  <aside class="incident-demo" aria-label="演示提醒">
    <div>
      <strong>演示提醒 · 网站响应偏慢</strong>
      <p>演示网站响应耗时 680 ms，超过 500 ms 的预警阈值。</p>
    </div>
    <button type="button" @click="emit('dismiss')">关闭演示</button>
  </aside>
</template>

<style scoped>
.incident-demo { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; padding: 8px 10px; margin: 0 0 7px; border: 1px dashed #806438; border-radius: 5px; background: #42301944; }
strong { color: #fbd690; font-size: 12px; }
p { margin: 3px 0 0; color: var(--console-muted); font-size: 11px; line-height: 1.5; }
button { flex: none; padding: 3px 5px; color: #fbd690; background: transparent; border: 1px solid #806438; border-radius: 4px; cursor: pointer; font: inherit; font-size: 11px; }
button:focus-visible { outline: 2px solid var(--console-cyan); outline-offset: 1px; }
</style>
