<script setup lang="ts">
import { onMounted, ref, watch } from "vue";

interface TrendOption {
  id: string;
  label: string;
  description: string;
  color: string;
  platformCount: number;
}

const props = defineProps<{ visible: boolean; selected: string[]; options: TrendOption[] }>();
const emit = defineEmits<{ (e: "close"): void; (e: "apply", selection: string[]): void }>();

const dialog = ref<HTMLDialogElement | null>(null);
const draft = ref<string[]>([]);

function syncVisibility(visible: boolean) {
  const element = dialog.value;
  if (!element) return;
  if (visible && !element.open) {
    draft.value = [...props.selected];
    element.showModal();
  } else if (!visible && element.open) {
    element.close();
  }
}

onMounted(() => syncVisibility(props.visible));
watch(() => props.visible, syncVisibility, { flush: "post" });

function closeOnBackdrop(event: MouseEvent) {
  const bounds = dialog.value?.getBoundingClientRect();
  if (bounds && (event.clientX < bounds.left || event.clientX > bounds.right ||
    event.clientY < bounds.top || event.clientY > bounds.bottom)) {
    emit("close");
  }
}

function apply() {
  emit("apply", props.options.filter((option) => draft.value.includes(option.id)).map((option) => option.id));
}
</script>

<template>
  <dialog
    ref="dialog"
    class="console-modal agency-trend-dialog"
    aria-labelledby="agency-trend-title"
    aria-describedby="agency-trend-description"
    @cancel.prevent="emit('close')"
    @keydown.esc.stop.prevent="emit('close')"
    @click.self="closeOnBackdrop"
  >
    <form @submit.prevent="apply">
      <header class="trend-dialog-heading">
        <h2 id="agency-trend-title">指标叠加</h2>
        <p id="agency-trend-description">设置同时应用到左侧小图和选中平台的大图。各条曲线按各自刻度绘制。</p>
      </header>

      <fieldset class="trend-options">
        <legend>选择叠加指标</legend>
        <label v-for="option in options" :key="option.id" class="trend-option" :style="{ '--trend-series-color': option.color }">
          <input v-model="draft" type="checkbox" :value="option.id" />
          <span class="trend-option-text">
            <span class="trend-option-label">{{ option.label }}</span>
            <small v-if="option.description">{{ option.description }}</small>
          </span>
          <span class="trend-option-count">{{ option.platformCount > 0 ? `${option.platformCount} 个平台` : '暂无数据' }}</span>
        </label>
      </fieldset>

      <footer class="trend-dialog-actions">
        <button type="button" @click="emit('close')">取消</button>
        <button type="submit" class="trend-apply">应用</button>
      </footer>
    </form>
  </dialog>
</template>

<style scoped>
.agency-trend-dialog {
  width: min(452px, calc(100vw - 24px));
  max-height: calc(100dvh - 24px);
  padding: 0;
  overflow: auto;
  border-radius: 6px;
}
.trend-dialog-heading { padding: 18px 18px 12px; border-bottom: 1px solid var(--console-line, #29465a); }
.trend-dialog-heading h2 { margin: 0; font-size: 17px; }
.trend-dialog-heading p { margin: 5px 0 0; color: var(--console-muted, #9fb4c7); font-size: 12px; line-height: 1.5; }
.trend-options { min-width: 0; margin: 12px 18px 16px; padding: 0; border: 0; }
.trend-options legend { padding: 0; color: var(--console-muted, #9fb4c7); font-size: 12px; }
.trend-option {
  display: grid;
  grid-template-columns: 16px minmax(0, 1fr) auto;
  gap: 10px;
  align-items: start;
  min-height: 44px;
  padding: 8px 6px;
  border-bottom: 1px solid var(--console-line, #29465a);
  cursor: pointer;
}
.trend-option:hover, .trend-option:focus-within { background: #75daff0e; }
.trend-option input { margin: 2px 0 0; width: 14px; height: 14px; accent-color: var(--trend-series-color); cursor: pointer; }
.trend-option-text { display: grid; gap: 2px; min-width: 0; overflow-wrap: anywhere; }
.trend-option-label { font-size: 13px; font-weight: 550; }
.trend-option-label::before {
  content: "";
  display: inline-block;
  width: 6px;
  height: 6px;
  margin-inline-end: 6px;
  vertical-align: 2px;
  border-radius: 50%;
  background: var(--trend-series-color);
}
.trend-option small, .trend-option-count { color: var(--console-muted, #9fb4c7); font-size: 11px; line-height: 1.4; }
.trend-option-count { margin-block: 1px; white-space: nowrap; }
.trend-dialog-actions { display: flex; justify-content: flex-end; gap: 8px; padding: 11px 18px 15px; border-top: 1px solid var(--console-line); background: var(--console-drawer); }
.trend-dialog-actions button {
  min-height: 30px;
  padding: 4px 12px;
  border: 1px solid transparent;
  border-radius: 3px;
  color: var(--console-muted, #9fb4c7);
  background: transparent;
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}
.trend-dialog-actions .trend-apply { border-color: #4b7288; color: var(--console-ink, #e3f7ff); }
.trend-dialog-actions button:hover { color: #e3f7ff; background: #75daff20; }
.agency-trend-dialog :is(button, input):focus-visible { outline: 2px solid var(--console-cyan, #75daff); outline-offset: 2px; }
@media (max-width: 380px) {
  .trend-dialog-heading, .trend-dialog-actions { padding-inline: 12px; }
  .trend-options { margin-inline: 12px; }
  .trend-option { gap: 6px; }
}
</style>
