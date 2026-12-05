<script setup lang="ts">
import { ref, watch } from "vue";
import type { ModuleAction } from "../types/contract";

const props = defineProps<{
  visible: boolean;
  moduleName: string;
  action: ModuleAction | null;
  submitting: boolean;
  error: string;
}>();

const emit = defineEmits<{
  (e: "cancel"): void;
  (e: "confirm", payload: Record<string, unknown>): void;
}>();

const inputValue = ref("");
const username = ref("");
const password = ref("");
const dialog = ref<HTMLDialogElement>();

watch([() => props.visible, dialog], ([visible, element]) => {
  if (visible && !element?.open) element?.showModal();
  else if (!visible && element?.open) element.close();
}, { flush: "post" });

watch(
  () => [props.visible, props.action?.id],
  () => {
    inputValue.value = "";
    username.value = "";
    password.value = "";
  }
);

function handleSubmit() {
  if (!props.action || props.submitting) return;
  if (props.action.input_type === "credentials") {
    if (!username.value || !password.value) return;
    emit("confirm", { username: username.value, password: password.value });
    password.value = "";
  } else if (props.action.input_type === "text" || props.action.input_type === "text_secret") {
    const val = inputValue.value.trim();
    if (!val) return;
    emit("confirm", { value: val });
    inputValue.value = "";
  } else {
    emit("confirm", {});
  }
}

function handleCancel() {
  if (!props.submitting) emit("cancel");
}
</script>

<template>
  <dialog ref="dialog" class="action-dialog console-modal" aria-labelledby="action-dialog-title" @click.self="handleCancel" @cancel.prevent="handleCancel">
    <div v-if="visible && action" class="modal-card">
      <div id="action-dialog-title" class="modal-title">{{ moduleName }} · {{ action.label }}</div>

      <p v-if="action.input_type === 'confirm'" class="modal-desc">
        {{ action.placeholder || `确认执行「${action.label}」操作吗？` }}
      </p>

      <template v-else-if="action.input_type === 'credentials'">
        <p v-if="action.placeholder" class="modal-desc">{{ action.placeholder }}</p>
        <label class="modal-credential-field">
          <span>账号</span>
          <input
            v-model="username"
            type="text"
            autocomplete="off"
            class="modal-input"
            :disabled="submitting"
            autofocus
            @keydown.enter.prevent="handleSubmit"
          />
        </label>
        <label class="modal-credential-field">
          <span>密码</span>
          <input
            v-model="password"
            type="password"
            autocomplete="new-password"
            class="modal-input"
            :disabled="submitting"
            @keydown.enter.prevent="handleSubmit"
          />
        </label>
      </template>

      <div v-else-if="action.input_type === 'text' || action.input_type === 'text_secret'" class="modal-field">
        <input
          v-model="inputValue"
          :type="action.input_type === 'text_secret' ? 'password' : 'text'"
          :placeholder="action.placeholder || '请输入内容'"
          autocomplete="off"
          class="modal-input"
          :disabled="submitting"
          autofocus
          @keydown.enter.prevent="handleSubmit"
        />
      </div>

      <p v-if="error" class="modal-desc modal-error" role="alert">{{ error }}</p>

      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" :disabled="submitting" :autofocus="action.input_type === 'confirm'" @click="handleCancel">
          取消
        </button>
        <button type="button" class="btn btn-primary" :disabled="submitting" @click="handleSubmit">
          {{ submitting ? "提交中..." : "确认" }}
        </button>
      </div>
    </div>
  </dialog>
</template>

<style scoped>
.action-dialog { max-width: calc(100vw - 24px); max-height: 90vh; padding: 0; border-radius: 12px; }
.action-dialog .modal-card { width: min(400px, calc(100vw - 26px)); border: 0; background: transparent; }
.action-dialog .modal-input { background: var(--console-drawer); border-color: var(--console-modal-border); }
.action-dialog .modal-input::placeholder { color: var(--console-muted); }
.action-dialog :is(.modal-input, .btn):focus-visible { outline: 2px solid var(--console-selection); outline-offset: 2px; }
.action-dialog .btn-primary { background: #075985; }
.action-dialog .btn-primary:hover:not(:disabled) { background: #0369a1; }
.modal-credential-field {
  display: grid;
  gap: 4px;
  color: var(--console-muted);
  font-size: 13px;
}

.modal-error {
  color: var(--console-danger);
}
</style>
