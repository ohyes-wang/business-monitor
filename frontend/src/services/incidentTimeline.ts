import { ref, shallowRef, watch, type Ref } from "vue";
import type { Incident, IncidentWindow } from "../types/contract";
import { fetchIncidentWindow } from "./client";

export function useIncidentTimeline(visible: Ref<boolean>, moduleId: Ref<string | null>, hours: Ref<number>) {
  const timeline = shallowRef<IncidentWindow | null>(null);
  const failed = ref(false);
  const revision = ref(0);
  watch([visible, moduleId, hours, revision], async ([active, id, range], previous, onCleanup) => {
    if (!active || id !== previous?.[1] || range !== previous?.[2]) timeline.value = null;
    failed.value = false;
    if (!active || !id) return;
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    try {
      const data = await fetchIncidentWindow(id, range, controller.signal);
      if (!controller.signal.aborted) timeline.value = data;
    } catch {
      if (!controller.signal.aborted) failed.value = true;
    }
  }, { immediate: true });

  function advance(end: number, updates: Incident[] = []) {
    const current = timeline.value;
    if (current && (end > current.end_at || updates.length)) {
      end = Math.max(end, current.end_at);
      const start = end - hours.value * 3600;
      const events = new Map(updates.map(i => [i.id, i]));
      const intervals = current.intervals.filter(i => i.end_at == null || i.end_at >= start).map(i =>
        events.has(i.incident.id) ? { ...i, incident: events.get(i.incident.id)! } : i);
      timeline.value = { start_at: start, end_at: end, intervals };
    }
  }
  return { timeline, failed, refresh: () => { revision.value++; }, advance };
}
