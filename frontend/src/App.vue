<script setup lang="ts">
import { getCurrentWebviewWindow } from "@tauri-apps/api/webviewWindow";
import Dashboard from "./windows/Dashboard.vue";
import HudWidget from "./windows/HudWidget.vue";

function resolveWindowLabel(): "hud" | "dashboard" {
  try {
    return getCurrentWebviewWindow().label === "dashboard" ? "dashboard" : "hud";
  } catch {
    const params = new URLSearchParams(window.location.search);
    return params.get("view") === "dashboard" ? "dashboard" : "hud";
  }
}

const windowLabel = resolveWindowLabel();
</script>

<template>
  <Dashboard v-if="windowLabel === 'dashboard'" />
  <HudWidget v-else />
</template>
