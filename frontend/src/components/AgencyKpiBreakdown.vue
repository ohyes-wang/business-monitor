<script setup lang="ts">
import { onBeforeUnmount, ref, useId, watch } from "vue";

const props = defineProps<{
  label: string;
  total: string;
  rows: { id: string; name: string; value: string; unavailable: boolean }[];
  active?: boolean;
}>();

const panelId = useId();
const trigger = ref<HTMLButtonElement>();
const panel = ref<HTMLElement>();
const expanded = ref(false);
let closeTimer: number | undefined;
let resizeObserver: ResizeObserver | undefined;
let pinned = false;

function clearCloseTimer() {
  window.clearTimeout(closeTimer);
  closeTimer = undefined;
}

function dismiss() {
  clearCloseTimer();
  pinned = false;
  if (panel.value?.matches(":popover-open")) panel.value.hidePopover();
}

function placePanel() {
  const surface = panel.value;
  const anchor = trigger.value?.getBoundingClientRect();
  if (!surface || !anchor) return;

  const edge = 8;
  const gap = 4;
  const viewport = document.documentElement;
  if (!anchor.width || anchor.bottom < 0 || anchor.top > viewport.clientHeight) {
    dismiss();
    return;
  }
  const width = Math.min(320, viewport.clientWidth - edge * 2);
  surface.style.width = `${width}px`;
  const left = Math.min(viewport.clientWidth - width - edge, Math.max(edge, anchor.left + (anchor.width - width) / 2));
  const spaceBelow = viewport.clientHeight - anchor.bottom - gap - edge;
  const spaceAbove = anchor.top - gap - edge;
  const above = spaceBelow < Math.min(surface.scrollHeight, 320) && spaceAbove > spaceBelow;

  surface.style.left = `${left}px`;
  surface.style.top = above ? "auto" : `${anchor.bottom + gap}px`;
  surface.style.bottom = above ? `${viewport.clientHeight - anchor.top + gap}px` : "auto";
  surface.style.maxHeight = `${Math.max(0, above ? spaceAbove : spaceBelow)}px`;
}

function open() {
  clearCloseTimer();
  if (props.active === false || !panel.value || panel.value.matches(":popover-open")) return;
  panel.value.showPopover();
  document.addEventListener("keydown", handleEscape, true);
  placePanel();
}

function scheduleClose() {
  clearCloseTimer();
  closeTimer = window.setTimeout(() => {
    if (!pinned && !trigger.value?.matches(":focus-visible, :hover") && !panel.value?.matches(":hover")) dismiss();
  }, 140);
}

function onTriggerEnter(event: PointerEvent) {
  if (event.pointerType !== "touch") open();
}

function onFocus() {
  if (trigger.value?.matches(":focus-visible")) open();
}

function togglePinned() {
  if (props.active === false) return;
  if (pinned) dismiss();
  else {
    pinned = true;
    open();
  }
}

function handleEscape(event: KeyboardEvent) {
  if (event.key !== "Escape" || !panel.value?.matches(":popover-open")) return;
  event.preventDefault();
  event.stopPropagation();
  dismiss();
}

function disconnectPositioning() {
  resizeObserver?.disconnect();
  resizeObserver = undefined;
  window.removeEventListener("resize", placePanel);
  document.removeEventListener("scroll", placePanel, true);
  document.removeEventListener("keydown", handleEscape, true);
}

function syncPopover() {
  expanded.value = Boolean(panel.value?.matches(":popover-open"));
  if (expanded.value) {
    placePanel();
    window.addEventListener("resize", placePanel);
    document.addEventListener("scroll", placePanel, true);
    const anchor = trigger.value;
    if (anchor && !resizeObserver) {
      resizeObserver = new ResizeObserver(placePanel);
      resizeObserver.observe(anchor);
    }
  } else {
    pinned = false;
    clearCloseTimer();
    disconnectPositioning();
  }
}

watch(() => props.active, (active) => {
  if (active === false) {
    dismiss();
    disconnectPositioning();
  }
});

onBeforeUnmount(() => {
  dismiss();
  disconnectPositioning();
});
</script>

<template>
  <div class="agency-kpi-breakdown">
    <button
      ref="trigger"
      class="agency-kpi-breakdown-trigger"
      type="button"
      :aria-expanded="expanded"
      :aria-controls="panelId"
      :popovertarget="panelId"
      @pointerenter="onTriggerEnter"
      @pointerleave="scheduleClose"
      @focus="onFocus"
      @blur="scheduleClose"
      @click.prevent="togglePinned"
    >
      <slot name="total"><strong>{{ total }}</strong></slot>
      <span class="agency-kpi-breakdown-label">{{ label }}</span>
    </button>

    <section
      :id="panelId"
      ref="panel"
      class="agency-kpi-breakdown-panel"
      popover="auto"
      :aria-labelledby="`${panelId}-title`"
      @toggle="syncPopover"
      @pointerenter="clearCloseTimer"
      @pointerleave="scheduleClose"
      @click.stop
    >
      <header class="agency-kpi-breakdown-heading">
        <h3 :id="`${panelId}-title`">{{ label }} · 平台明细</h3>
        <span>{{ total }}</span>
      </header>
      <dl v-if="rows.length" class="agency-kpi-breakdown-rows">
        <div v-for="row in rows" :key="row.id" class="agency-kpi-breakdown-row">
          <dt>{{ row.name }}</dt>
          <dd :data-unavailable="row.unavailable || undefined" :title="row.unavailable ? '暂无有效数据' : undefined">{{ row.value }}</dd>
        </div>
      </dl>
      <p v-else class="agency-kpi-breakdown-empty">暂无平台明细</p>
    </section>
  </div>
</template>

<style scoped>
.agency-kpi-breakdown { width: 100%; min-width: 0; }
.agency-kpi-breakdown-trigger {
  width: 100%; display: grid; justify-items: center; gap: 2px; border: 0; border-radius: 4px; padding: 0;
  background: transparent; color: inherit; font: inherit; text-align: inherit; cursor: pointer;
}
.agency-kpi-breakdown-trigger:focus-visible { outline: 2px solid var(--console-selection); outline-offset: 2px; }
.agency-kpi-breakdown-label { font-size: var(--kpi-label-size, 12px); color: var(--console-muted); }
.agency-kpi-breakdown-trigger:is(:hover, [aria-expanded="true"]) .agency-kpi-breakdown-label { color: var(--console-ink); }
.agency-kpi-breakdown-panel {
  position: fixed; inset: auto; margin: 0; padding: 0; overflow: auto; overscroll-behavior: contain;
  border: 1px solid var(--console-modal-border); border-radius: 8px;
  color: var(--console-ink); background: var(--console-modal); box-shadow: 0 14px 38px #000a;
  text-align: left; font-size: 12px; font-variant-numeric: tabular-nums;
  scrollbar-width: thin; scrollbar-color: var(--console-scroll) transparent;
}
.agency-kpi-breakdown-heading {
  position: sticky; top: 0; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 3px 12px;
  align-items: baseline; padding: 10px 12px; border-bottom: 1px solid var(--console-line); background: var(--console-modal);
}
.agency-kpi-breakdown-heading h3 { margin: 0; font-size: 12px; font-weight: 650; }
.agency-kpi-breakdown-heading span { color: var(--kpi-breakdown-total, var(--console-cyan)); font-weight: 650; overflow-wrap: anywhere; }
.agency-kpi-breakdown-rows { margin: 0; padding: 3px 12px; }
.agency-kpi-breakdown-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: baseline; gap: 8px; padding: 6px 0; }
.agency-kpi-breakdown-row + .agency-kpi-breakdown-row { border-top: 1px solid var(--console-card-border); }
.agency-kpi-breakdown-row dt { overflow-wrap: anywhere; }
.agency-kpi-breakdown-row dd { margin: 0; max-width: 38vw; text-align: right; overflow-wrap: anywhere; font-weight: 600; }
.agency-kpi-breakdown-row dd[data-unavailable] { color: var(--console-muted); font-weight: 400; }
.agency-kpi-breakdown-empty { margin: 0; padding: 10px 12px; color: var(--console-muted); }
</style>
