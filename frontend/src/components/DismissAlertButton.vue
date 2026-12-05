<script setup lang="ts">
import { ref } from "vue";
import { executeModuleAction } from "../services/client";

const props = defineProps<{ moduleId: string; alertKey: string }>();
const emit = defineEmits<{ (e: "dismissed", moduleId: string, alertKey: string): void }>();
const saving = ref(false);
const failed = ref(false);

async function dismissAlert() {
  if (saving.value) return;
  const { moduleId, alertKey } = props;
  saving.value = true;
  failed.value = false;
  try {
    const result = await executeModuleAction(moduleId, "dismiss_alert", { key: alertKey });
    if (result.ok) {
      emit("dismissed", moduleId, alertKey);
    } else {
      failed.value = true;
    }
  } catch {
    failed.value = true;
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <span class="alert-dismiss" @click.stop>
    <button type="button" class="btn-xs" :disabled="saving" @click="dismissAlert">
      {{ saving ? "正在关闭" : "关闭提示" }}
    </button>
    <span v-if="failed" class="alert-dismiss-error" role="status">关闭失败，请重试</span>
  </span>
</template>
