<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, shallowRef, ref, watch } from "vue";
import { hasCurrentServerSamples, readServerSiteChecks, readWebsiteCheck, type ServerSiteCheck } from "../services/serverSites";
import type { ModuleSnapshot, ModuleStatus } from "../types/contract";
import type { CollectionFeedbackMap } from "../services/collectionFeedback";

const props = defineProps<{
  servers: ModuleSnapshot[];
  websites: ModuleSnapshot[];
  serverOrder: string[];
  selectedModuleId: string | null;
  selectedMetricKey: string;
  active: boolean;
  activePolls?: Record<string, string | undefined>;
  feedback?: CollectionFeedbackMap;
}>();

const emit = defineEmits<{
  select: [moduleId: string, metricKey?: string];
}>();

const fields = [
  { key: "cpu", label: "CPU" },
  { key: "memory", label: "内存" },
  { key: "disk", label: "系统盘" },
];
const palette = ["#75daff", "#7cdeb5", "#c1aaff", "#ffbd76", "#f49dc9", "#a7db79", "#93b6ff", "#efdd83"];
const colors = computed(() => new Map(props.serverOrder.map((id, index) => [
  id, palette[index] ?? `hsl(${Math.round((index - palette.length) * 137.508 + 30) % 360} 75% 74%)`,
])));

function percent(value: number | null | undefined): number | null {
  return value != null && Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : null;
}

const servers = computed(() => props.servers.map((module) => {
  const current = hasCurrentServerSamples(module);
  const metrics = new Map(module.detail.metrics.map((metric) => [metric.key, metric]));
  const alias = metrics.get("ssh_alias")?.value;
  const ssh = metrics.get("ssh_status");
  const resources = fields.map((field) => {
    const metric = current ? metrics.get(field.key) : undefined;
    const value = percent(metric?.numeric_value);
    const level = value === null ? "missing" : value < 70 ? "ok" : value <= 85 ? "warn" : "error";
    return { ...field, value, level, display: value == null ? "—" : metric?.value, warn: metric?.status === "warn" };
  });
  let status = ssh?.status ?? module.status;
  let statusText = "";
  if (!current) {
    status = module.status;
    statusText = status === "stale" ? "数据陈旧" : status === "auth_expired" ? "凭证失效" : "采集失败";
  } else if (status === "error") {
    statusText = ssh ? "SSH 采集失败" : "探针异常";
  } else if (resources.some((resource) => resource.warn)) {
    status = "warn";
    statusText = "资源预警";
  } else if (!ssh && module.summary.alert_fingerprint?.startsWith("site_")) {
    status = "ok";
  } else if (status === "warn") {
    statusText = "资源预警";
  }

  return {
    id: module.module_id,
    color: colors.value.get(module.module_id),
    name: module.name,
    alias: alias && alias !== "—" ? alias : "",
    probeSource: metrics.get("probe_source")?.value,
    ssh: Boolean(ssh || alias),
    metricKey: module.detail.chart_series_keys.includes("cpu") ? "cpu"
      : module.detail.chart_series_keys.find((key) => !key.startsWith("site_")),
    resources,
    fallback: current && !resources.some((resource) => resource.value != null) && !ssh
      ? [module.summary.badge_label, module.summary.badge_value].filter(Boolean).join(" ")
      : "",
    status,
    statusText,
    dismissed: module.summary.alert_dismissed,
  };
}));

const sites = computed(() => [
  ...props.servers.flatMap((module) => readServerSiteChecks(module).map((site) => ({
    ...site, moduleId: module.module_id, color: colors.value.get(module.module_id),
    dismissed: module.summary.alert_dismissed,
  }))),
  ...props.websites.flatMap((module) => {
    const site = readWebsiteCheck(module);
    return site ? [{
      ...site, moduleId: module.module_id, color: colors.value.get(module.parent_server_id ?? ""),
      dismissed: module.summary.alert_dismissed,
    }] : [];
  }),
]);
const siteSelected = computed(() => sites.value.some((site) =>
  site.moduleId === props.selectedModuleId && site.latencyKey === props.selectedMetricKey));
const resourceLegend = computed(() => {
  const usesSsh = servers.value.some((server) => server.ssh);
  const usesHttp = servers.value.some((server) => !server.ssh);
  return usesSsh && usesHttp ? "SSH / HTTP 资源采集" : usesSsh ? "SSH 资源采集" : "HTTP 资源采集";
});

function siteReading(site: ServerSiteCheck): string {
  if (site.status === "stale") return site.result ? "结果待更新" : "等待探测";
  const status = site.httpStatus?.numeric_value != null ? site.httpStatus.value : "";
  const reason = site.result?.value !== status && (site.status !== "ok" || !status) ? site.result?.value : "";
  return [status, reason].filter(Boolean).join(" · ") || "—";
}

function siteLatency(site: ServerSiteCheck): string {
  if (site.status === "stale") return "—";
  const value = site.latency?.numeric_value;
  return value != null && Number.isFinite(value) ? `${Math.round(value)} ms` : "—";
}

function siteTitle(site: ServerSiteCheck): string {
  if (site.id === "main") return site.host || site.label;
  return site.host && site.label !== site.host && !site.label.endsWith(` · ${site.host}`)
    ? `${site.label} · ${site.host}` : site.label;
}

interface Point { x: number; y: number }
interface Destination {
  key: string;
  moduleId: string;
  color?: string;
  label: string;
  status: ModuleStatus;
  selected: boolean;
  dismissed?: boolean;
}
interface Wire extends Destination {
  end: Point;
  labelX: number;
  site: boolean;
  path: string;
  phase: number;
  alertActive: boolean;
}

const stage = ref<HTMLElement>();
const sourcePin = ref<HTMLElement>();
const bounds = shallowRef({ width: 0, height: 0 });
const source = shallowRef<Point>();
const pins = shallowRef(new Map<string, Point>());
const hoveredKey = ref<string | null>(null);
const reducedMotion = ref(false);
const documentVisible = ref(true);
const visible = computed(() => props.active && documentVisible.value);
const motionEnabled = computed(() => visible.value && !reducedMotion.value);
const runningPolls = computed(() => visible.value ? props.activePolls ?? {} : {});
const vStartPacket = {
  mounted(element: SVGAnimationElement) {
    if (typeof element.beginElement === "function") element.beginElement();
  },
};

function pointWithin(element: Element, frame: DOMRect): Point {
  const rect = element.getBoundingClientRect();
  return { x: rect.left - frame.left, y: rect.top - frame.top };
}

function readGeometry() {
  if (!visible.value || !stage.value || !sourcePin.value) return;
  const frame = stage.value.getBoundingClientRect();
  if (!frame.width || !frame.height) return;

  bounds.value = { width: frame.width, height: frame.height };
  source.value = pointWithin(sourcePin.value, frame);
  pins.value = new Map(Array.from(stage.value.querySelectorAll<HTMLElement>("[data-wire]"), (pin) => [
    pin.getAttribute("data-wire")!, pointWithin(pin, frame),
  ]));
}

function serverKey(id: string) { return `server:${id}`; }
function siteKey(moduleId: string, id: string) { return `site:${moduleId}:${id}`; }

const wires = computed(() => {
  const origin = source.value;
  if (!origin) return [];

  const draw = (endpoints: Destination[], site: boolean): Wire[] =>
    endpoints.flatMap((item, index) => {
      const end = pins.value.get(item.key);
      if (!end) return [];
      const dx = end.x - origin.x;
      // Reserve a horizontal segment near each node so adjacent labels stay on separate rows.
      const run = Math.sign(dx) * Math.min(64, Math.abs(dx) * 0.72);
      const turn = end.x - run;
      const bend = (turn - origin.x) * 0.58;
      const path = `M${origin.x},${origin.y} C${origin.x + bend},${origin.y} ${turn - bend},${end.y} ${turn},${end.y} H${end.x}`;
      const alertActive = ["warn", "error", "auth_expired"].includes(item.status) && !item.dismissed;
      return [{
        ...item,
        end,
        site,
        path,
        labelX: end.x - run / 2,
        phase: -0.72 * index - (site ? 1.35 : 0),
        alertActive,
      }];
    });

  return [...draw(servers.value.map((server) => ({
    key: serverKey(server.id), moduleId: server.id, status: server.status,
    color: server.color, label: server.ssh ? "SSH" : "HTTP",
    selected: props.selectedModuleId === server.id && !siteSelected.value, dismissed: server.dismissed,
  })), false), ...draw(sites.value.map((site) => ({
    key: siteKey(site.moduleId, site.id), moduleId: site.moduleId, status: site.status, dismissed: site.dismissed,
    color: site.color, label: siteLatency(site),
    selected: props.selectedModuleId === site.moduleId && props.selectedMetricKey === site.latencyKey,
  })), true)];
});

const anyPolling = computed(() => wires.value.some((wire) => Boolean(runningPolls.value[wire.moduleId])));
const anyReturning = computed(() => wires.value.some((wire) =>
  Boolean(props.feedback?.[wire.moduleId]) && (!wire.site || wire.status !== "stale")));

function wireReturnActive(wire: Wire): boolean {
  return Boolean(props.feedback?.[wire.moduleId]) && (!wire.site || wire.status !== "stale");
}

function wireClasses(wire: Wire) {
  return [
    `wire-${wire.status}`,
    wire.site ? "wire-site" : "wire-server",
    {
      "wire-selected": wire.selected,
      "wire-hovered": hoveredKey.value === wire.key,
      "wire-polling": Boolean(runningPolls.value[wire.moduleId]),
      "wire-returning": wireReturnActive(wire),
      "wire-alert-active": wire.alertActive,
    },
  ];
}

let observer: ResizeObserver | undefined;
let media: MediaQueryList | undefined;
function updateMotionPreference() { reducedMotion.value = media?.matches ?? false; }
function onVisibilityChange() { documentVisible.value = !document.hidden; }

onMounted(() => {
  media = matchMedia("(prefers-reduced-motion: reduce)");
  updateMotionPreference();
  media.addEventListener("change", updateMotionPreference);
  document.addEventListener("visibilitychange", onVisibilityChange);
  onVisibilityChange();
  observer = new ResizeObserver(readGeometry);
  if (stage.value) observer.observe(stage.value);
  readGeometry();
});
onBeforeUnmount(() => {
  observer?.disconnect();
  media?.removeEventListener("change", updateMotionPreference);
  document.removeEventListener("visibilitychange", onVisibilityChange);
});
watch(stage, (element, previous) => {
  if (previous) observer?.unobserve(previous);
  if (element) observer?.observe(element);
});
watch([servers, sites, visible], readGeometry, { flush: "post" });
</script>

<template>
  <section class="dashboard-panel collection-topology" aria-label="采集链路">
    <header class="topology-heading">
      <h2>采集链路</h2>
      <div v-if="servers.length || sites.length" class="topology-legend">
        <span v-if="servers.length"><i aria-hidden="true"></i>{{ resourceLegend }}</span>
        <span v-if="sites.length"><i class="legend-site" aria-hidden="true"></i>HTTPS 本机直测</span>
      </div>
    </header>
    <p v-if="!servers.length && !sites.length" class="topology-empty">暂无服务器或网站采样</p>
    <div v-else class="topology-scroll">
      <div
        ref="stage"
        class="topology-stage"
        :class="{
          'stage-has-hover': hoveredKey !== null,
          'stage-polling': anyPolling,
        }"
      >
        <svg class="topology-wires" :viewBox="`0 0 ${bounds.width || 1} ${bounds.height || 1}`" aria-hidden="true">
          <defs>
            <filter id="topo-glow" x="-30%" y="-60%" width="160%" height="220%">
              <feGaussianBlur stdDeviation="2.4" result="blur" />
              <feMerge>
                <feMergeNode in="blur" />
                <feMergeNode in="SourceGraphic" />
              </feMerge>
            </filter>
            <filter id="topo-glow-strong" x="-50%" y="-80%" width="200%" height="260%">
              <feGaussianBlur stdDeviation="4" result="blur" />
              <feMerge>
                <feMergeNode in="blur" />
                <feMergeNode in="SourceGraphic" />
              </feMerge>
            </filter>
            <radialGradient id="topo-source-aura" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stop-color="#75daff" stop-opacity="0.46" />
              <stop offset="48%" stop-color="#38bdf8" stop-opacity="0.16" />
              <stop offset="100%" stop-color="#38bdf8" stop-opacity="0" />
            </radialGradient>
            <radialGradient id="topo-source-core" cx="42%" cy="38%" r="60%">
              <stop offset="0%" stop-color="#ffffff" />
              <stop offset="55%" stop-color="#ccf4ff" />
              <stop offset="100%" stop-color="#5ccfff" />
            </radialGradient>
          </defs>

          <!-- 连线层：底轨 + 主纤 + 流光 + 采集发射束 + 回传束 -->
          <g
            v-for="wire in wires"
            :key="wire.key"
            class="wire-group"
            :class="wireClasses(wire)"
            :style="{ '--group-color': wire.color, '--wire-delay': `${wire.phase}s` }"
          >
            <!-- 底层光缆套管/辉光底轨 -->
            <path :d="wire.path" class="wire-rail" />

            <!-- 选中/悬浮/告警/采集中时的高亮辉光层 -->
            <path
              v-if="wire.selected || hoveredKey === wire.key || wire.alertActive || runningPolls[wire.moduleId] || wireReturnActive(wire)"
              :d="wire.path"
              class="wire-glow"
              filter="url(#topo-glow)"
            />

            <!-- 主信号线 -->
            <path
              :d="wire.path"
              class="wire-trace"
              :class="{ 'wire-trace-flowing': motionEnabled && wire.site && wire.status === 'ok' }"
              :stroke-dasharray="wire.site ? '3.5 4.5' : undefined"
            />

            <!-- 告警脉冲流（故障/预警未忽略时） -->
            <path
              v-if="motionEnabled && wire.alertActive && !runningPolls[wire.moduleId]"
              :d="wire.path"
              pathLength="100"
              class="wire-alert-pulse"
              filter="url(#topo-glow)"
            />

            <!-- 常驻健康巡航流光（贴合贝塞尔曲率的彗星微光束） -->
            <g
              v-if="motionEnabled && wire.status === 'ok' && !runningPolls[wire.moduleId]"
              class="wire-ambient"
              :data-module="wire.moduleId"
            >
              <path :d="wire.path" pathLength="100" class="ambient-beam-trail" />
              <path :d="wire.path" pathLength="100" class="ambient-beam-core" filter="url(#topo-glow)" />
            </g>

            <!-- 正在采集：双段高速能量流光束 + 切线领跑光核 -->
            <g
              v-if="motionEnabled && runningPolls[wire.moduleId]"
              :key="runningPolls[wire.moduleId]"
              class="wire-packet"
              :data-module="wire.moduleId"
            >
              <path :d="wire.path" pathLength="100" class="packet-beam-glow" filter="url(#topo-glow-strong)" />
              <path :d="wire.path" pathLength="100" class="packet-beam-core" />
              <path :d="wire.path" pathLength="100" class="packet-beam-echo" />
              <g class="packet-head">
                <animateMotion
                  v-start-packet
                  :path="wire.path"
                  begin="indefinite"
                  dur="0.88s"
                  repeatCount="indefinite"
                  rotate="auto"
                />
                <ellipse rx="9.5" ry="3.4" class="packet-halo" filter="url(#topo-glow-strong)" />
                <ellipse rx="4.2" ry="1.6" class="packet-core" />
              </g>
            </g>

            <!-- 采集完成回传：逆向高速流光束 + 逆向光核 -->
            <g
              v-if="motionEnabled && wireReturnActive(wire)"
              :key="feedback?.[wire.moduleId]?.id"
              class="wire-return"
              :data-module="wire.moduleId"
            >
              <path :d="wire.path" pathLength="100" class="return-beam-glow" filter="url(#topo-glow-strong)" />
              <path :d="wire.path" pathLength="100" class="return-beam-core" />
              <g class="return-head">
                <animateMotion
                  v-start-packet
                  :path="wire.path"
                  begin="indefinite"
                  dur="0.68s"
                  keyPoints="1;0"
                  keyTimes="0;1"
                  calcMode="spline"
                  keySplines="0.22 0.61 0.36 1"
                  rotate="auto"
                  fill="freeze"
                />
                <ellipse rx="8.5" ry="3.2" class="return-halo" filter="url(#topo-glow-strong)" />
                <ellipse rx="3.8" ry="1.5" class="return-core" />
              </g>
            </g>
          </g>

          <!-- 端点与链路标签层 -->
          <g
            v-for="wire in wires"
            :key="`signal:${wire.key}`"
            class="wire-endpoint"
            :class="wireClasses(wire)"
            :style="{ '--group-color': wire.color }"
          >
            <!-- 采集中端点雷达锁定波 -->
            <circle
              v-if="motionEnabled && runningPolls[wire.moduleId]"
              :cx="wire.end.x"
              :cy="wire.end.y"
              r="3.5"
              class="end-poll-ping"
            />
            <!-- 回传触发瞬间端点扩散波纹 -->
            <circle
              v-if="motionEnabled && wireReturnActive(wire)"
              :key="`impact:${feedback?.[wire.moduleId]?.id}`"
              :cx="wire.end.x"
              :cy="wire.end.y"
              r="3.5"
              class="end-return-ripple"
            />
            <!-- 端点外环 + 实心核 -->
            <circle :cx="wire.end.x" :cy="wire.end.y" :r="wire.selected || hoveredKey === wire.key ? 6.2 : 5" class="signal-end-ring" />
            <circle :cx="wire.end.x" :cy="wire.end.y" :r="wire.selected || hoveredKey === wire.key ? 3.5 : 2.7" class="signal-end" />
            <circle v-if="runningPolls[wire.moduleId] && !motionEnabled" :cx="wire.end.x" :cy="wire.end.y" r="6" class="signal-active" />
            <text :x="wire.labelX" :y="wire.end.y - 6.5" class="wire-label">{{ wire.label }}</text>
          </g>

          <!-- 中心发射核心（本机采集） -->
          <g
            v-if="source"
            class="topology-core"
            :class="{
              'source-moving': motionEnabled,
              'source-polling': anyPolling,
              'source-receiving': anyReturning,
            }"
          >
            <!-- 柔和径向氛围光晕 -->
            <circle :cx="source.x" :cy="source.y" r="34" fill="url(#topo-source-aura)" class="source-aura" />

            <!-- 采集活跃时的雷达扩散波 -->
            <template v-if="motionEnabled && anyPolling">
              <circle :cx="source.x" :cy="source.y" r="10" class="source-radar-wave" />
              <circle :cx="source.x" :cy="source.y" r="10" class="source-radar-wave source-radar-wave-delay" />
            </template>

            <!-- 回传吸收光环 -->
            <circle
              v-if="motionEnabled && anyReturning"
              :cx="source.x"
              :cy="source.y"
              r="14"
              class="source-absorb-ring"
            />

            <!-- 外圈精密刻度旋转轨道 -->
            <circle :cx="source.x" :cy="source.y" r="24" class="source-ring source-orbit" />
            <!-- 中圈双弧扫描环 -->
            <circle :cx="source.x" :cy="source.y" r="16.5" class="source-ring source-arc" />
            <!-- 内圈呼吸能量环 -->
            <circle :cx="source.x" :cy="source.y" r="10" class="source-ring source-inner-ring" />
            <!-- 冰白核心 -->
            <circle :cx="source.x" :cy="source.y" r="5" fill="url(#topo-source-core)" class="source-heart" filter="url(#topo-glow-strong)" />
          </g>
        </svg>

        <div v-if="servers.length" class="topology-destinations topology-servers">
          <h3>服务器资源</h3>
          <button
            v-for="server in servers"
            :key="server.id"
            type="button"
            class="topology-node"
            :class="`node-${server.status}`"
            :style="{ '--group-color': server.color }"
            :data-server-id="server.id"
            :data-route="server.ssh ? 'ssh' : 'http'"
            :data-active-poll="runningPolls[server.id]"
            :data-collecting-result="visible ? feedback?.[server.id]?.id : undefined"
            :aria-pressed="selectedModuleId === server.id && !siteSelected"
            :aria-description="runningPolls[server.id] ? '正在采集' : undefined"
            @mouseenter="hoveredKey = serverKey(server.id)"
            @mouseleave="hoveredKey = null"
            @focus="hoveredKey = serverKey(server.id)"
            @blur="hoveredKey = null"
            @click="emit('select', server.id, server.metricKey)"
          >
            <span class="topology-pin" :data-wire="serverKey(server.id)" aria-hidden="true"></span>
            <span class="topology-identity">
              <strong>{{ server.name }}</strong>
              <small v-if="server.alias || server.probeSource">{{ server.alias || server.probeSource }}</small>
            </span>
            <span v-if="server.statusText" class="topology-node-info">
              <span class="topology-status">{{ server.statusText }}</span>
            </span>
            <small v-if="server.fallback">{{ server.fallback }}</small>
            <span v-else class="topology-resources">
              <span v-for="resource in server.resources" :key="resource.key" class="topology-resource" :data-resource-level="resource.level">
                <span>{{ resource.label }}</span><b>{{ resource.display }}</b>
                <i :style="{ '--usage': `${resource.value ?? 0}%` }" aria-hidden="true"></i>
              </span>
            </span>
          </button>
        </div>

        <div class="topology-source">
          <span class="topology-source-label">本机采集</span>
          <span ref="sourcePin" class="topology-pin" aria-hidden="true"></span>
        </div>

        <div v-if="sites.length" class="topology-destinations topology-sites">
          <h3>HTTPS 探测</h3>
          <button
            v-for="site in sites"
            :key="siteKey(site.moduleId, site.id)"
            type="button"
            class="topology-node topology-site"
            :class="`node-${site.status}`"
            :style="{ '--group-color': site.color }"
            :data-site-id="site.id"
            :data-site-module-id="site.moduleId"
            data-route="https"
            :data-active-poll="runningPolls[site.moduleId]"
            :data-collecting-result="visible && site.status !== 'stale' ? feedback?.[site.moduleId]?.id : undefined"
            :aria-pressed="selectedModuleId === site.moduleId && selectedMetricKey === site.latencyKey"
            :aria-label="`${siteTitle(site)}，${siteReading(site)}${siteLatency(site) === '—' ? '' : `，延迟 ${siteLatency(site)}`}`"
            :aria-description="runningPolls[site.moduleId] ? '正在探测' : undefined"
            @mouseenter="hoveredKey = siteKey(site.moduleId, site.id)"
            @mouseleave="hoveredKey = null"
            @focus="hoveredKey = siteKey(site.moduleId, site.id)"
            @blur="hoveredKey = null"
            @click="emit('select', site.moduleId, site.latencyKey)"
          >
            <span class="topology-pin" :data-wire="siteKey(site.moduleId, site.id)" aria-hidden="true"></span>
            <strong>{{ siteTitle(site) }}</strong>
            <span class="topology-node-info">
              <span class="topology-status">{{ siteReading(site) }}</span>
            </span>
          </button>
        </div>
      </div>
    </div>
    <slot name="extra" />
  </section>
</template>

<style scoped>
.collection-topology {
  --wire-blue: #75daff;
  --wire-ice: #e4f9ff;
  --wire-amber: #ffb95d;
  --wire-red: #ff7e82;
  --wire-purple: #c596ff;
  --wire-muted: #9eb7ca;
  --wire-mint: #8ae8d5;
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
}
.topology-heading { display: flex; flex: none; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: 3px 10px; margin-bottom: 5px; }
.topology-heading h2 { margin: 0; font-size: 15px; font-weight: 650; letter-spacing: .02em; }
.topology-legend { display: flex; flex-wrap: wrap; gap: 5px 13px; color: var(--wire-muted); font-size: 12px; }
.topology-legend i { display: inline-block; width: 18px; margin-right: 4px; border-top: 1.5px solid var(--wire-blue); vertical-align: 3px; }
.topology-legend .legend-site { border-top-style: dashed; }
.topology-empty { display: grid; flex: 1; place-items: center; min-height: 112px; margin: 0; color: var(--wire-muted); font-size: 13px; }
.topology-scroll { flex: none; min-width: 0; max-height: 310px; overflow: auto; overscroll-behavior: contain; scrollbar-width: thin; scrollbar-color: #36566a transparent; }

.topology-stage {
  position: relative;
  isolation: isolate;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 68px minmax(0, 1fr);
  column-gap: clamp(46px, 10cqi, 144px);
  min-width: 360px;
  max-width: 1080px;
  margin-inline: auto;
  align-items: stretch;
  padding: 6px 10px;
  background:
    radial-gradient(ellipse 46% 62% at 50% 50%, rgba(18, 66, 104, 0.42), transparent 72%),
    radial-gradient(circle at 50% 50%, rgba(56, 189, 248, 0.08), transparent 42%);
}
.topology-wires {
  position: absolute;
  inset: 0;
  z-index: -1;
  width: 100%;
  height: 100%;
  overflow: visible;
  pointer-events: none;
}

/* 信号色与告警色语义映射 */
.topology-wires g,
.topology-node {
  --signal: var(--group-color, var(--wire-blue));
  --wire-color: var(--signal);
  --return-color: color-mix(in srgb, var(--signal) 45%, #b8fff0);
}
.topology-wires .wire-warn.wire-alert-active {
  --alert-signal: var(--wire-amber);
  --wire-color: var(--wire-amber);
  --return-color: var(--wire-amber);
}
.topology-wires .wire-error.wire-alert-active {
  --alert-signal: var(--wire-red);
  --wire-color: var(--wire-red);
  --return-color: var(--wire-red);
}
.topology-wires .wire-auth_expired.wire-alert-active {
  --alert-signal: var(--wire-purple);
  --wire-color: var(--wire-purple);
  --return-color: var(--wire-purple);
}

/* 悬浮聚焦时其余非活跃连线平滑退让 */
.wire-group,
.wire-endpoint {
  transition: opacity 0.22s ease;
}
.stage-has-hover .wire-group:not(.wire-hovered):not(.wire-selected):not(.wire-polling):not(.wire-returning),
.stage-has-hover .wire-endpoint:not(.wire-hovered):not(.wire-selected):not(.wire-polling):not(.wire-returning) {
  opacity: 0.34;
}

/* 底层光缆套管暗轨 */
.wire-rail {
  fill: none;
  stroke: var(--wire-color);
  stroke-width: 3.4;
  stroke-linecap: round;
  opacity: 0.09;
  transition: opacity 0.24s ease, stroke-width 0.24s ease;
}
.wire-selected .wire-rail,
.wire-hovered .wire-rail {
  opacity: 0.22;
  stroke-width: 4.5;
}
.wire-polling .wire-rail {
  opacity: 0.28;
  stroke-width: 4.8;
  animation: rail-surge 0.9s ease-in-out infinite;
}
.wire-returning .wire-rail {
  opacity: 0.32;
  stroke-width: 5;
}
.wire-stale .wire-rail { opacity: 0.04; }

/* 发光辉光层 */
.wire-glow {
  fill: none;
  stroke: var(--alert-signal, var(--wire-color));
  stroke-width: 3.2;
  stroke-linecap: round;
  opacity: 0.34;
  transition: opacity 0.24s ease;
}
.wire-polling .wire-glow {
  opacity: 0.52;
  stroke-width: 3.8;
}
.wire-returning .wire-glow {
  stroke: var(--return-color);
  opacity: 0.56;
}
.wire-alert-active .wire-glow {
  animation: alert-breathe 1.8s ease-in-out infinite;
}

/* 主纤信号线 */
.wire-trace {
  fill: none;
  stroke: var(--wire-color);
  stroke-width: 1.3;
  stroke-linecap: round;
  opacity: 0.58;
  transition: opacity 0.22s ease, stroke-width 0.22s ease;
}
.wire-stale .wire-trace { opacity: 0.28; }
.wire-alert-active .wire-trace { opacity: 0.88; stroke-width: 1.5; }
.wire-selected .wire-trace,
.wire-hovered .wire-trace { opacity: 0.96; stroke-width: 1.85; }
.wire-polling .wire-trace { opacity: 0.95; stroke-width: 1.65; }
.wire-returning .wire-trace { opacity: 0.98; stroke-width: 1.75; }

/* HTTPS 虚线缓慢流动 */
.wire-trace-flowing {
  animation: dash-march 1.6s linear infinite;
}

/* 告警链路脉冲光束 */
.wire-alert-pulse {
  --beam-len: 14;
  fill: none;
  stroke: var(--alert-signal, var(--wire-red));
  stroke-width: 2.4;
  stroke-linecap: round;
  stroke-dasharray: var(--beam-len) 130;
  stroke-dashoffset: var(--beam-len);
  animation: beam-outbound-exit 1.55s cubic-bezier(0.35, 0, 0.25, 1) infinite;
  animation-delay: var(--wire-delay, 0s);
}

/* 常驻健康巡航流光（贴合曲率的双层彗星束，头部严格对齐） */
.ambient-beam-trail,
.ambient-beam-core {
  fill: none;
  stroke-linecap: round;
  stroke-dasharray: var(--beam-len) 130;
  stroke-dashoffset: var(--beam-len);
  animation: ambient-cruise 3.8s cubic-bezier(0.32, 0.08, 0.68, 0.92) infinite;
  animation-delay: var(--wire-delay, 0s);
}
.ambient-beam-trail {
  --beam-len: 16;
  stroke: var(--wire-color);
  stroke-width: 3.1;
  opacity: 0.36;
}
.ambient-beam-core {
  --beam-len: 4.5;
  stroke: color-mix(in srgb, var(--wire-color) 28%, #ffffff);
  stroke-width: 1.5;
  opacity: 0.9;
}
.wire-hovered .ambient-beam-trail,
.wire-selected .ambient-beam-trail { opacity: 0.56; }
.wire-hovered .ambient-beam-core,
.wire-selected .ambient-beam-core { opacity: 1; }

/* 采集发出：高速能量流光束（头部与 animateMotion 0->100 精准同步） */
.packet-beam-glow,
.packet-beam-core,
.packet-beam-echo {
  fill: none;
  stroke-linecap: round;
  stroke-dasharray: var(--beam-len) 130;
  stroke-dashoffset: var(--beam-len);
}
.packet-beam-glow {
  --beam-len: 26;
  stroke: var(--wire-color);
  stroke-width: 4.4;
  opacity: 0.72;
  animation: beam-outbound 0.88s linear infinite;
}
.packet-beam-core {
  --beam-len: 11;
  stroke: color-mix(in srgb, var(--wire-color) 16%, #ffffff);
  stroke-width: 2;
  opacity: 0.98;
  animation: beam-outbound 0.88s linear infinite;
}
.packet-beam-echo {
  --beam-len: 8;
  stroke: var(--wire-color);
  stroke-width: 1.7;
  opacity: 0.52;
  animation: beam-outbound 0.88s linear infinite;
  animation-delay: -0.44s;
}
.packet-halo {
  fill: var(--wire-color);
  opacity: 0.58;
}
.packet-core {
  fill: #ffffff;
}

/* 采集完成回传：逆向高速流光束（前端与 animateMotion 1->0 精准同步） */
.wire-return {
  animation: return-fade 0.72s ease-out forwards;
}
.return-beam-glow,
.return-beam-core {
  fill: none;
  stroke-linecap: round;
  stroke-dasharray: var(--beam-len) 130;
  stroke-dashoffset: -100;
  animation: beam-inbound 0.68s cubic-bezier(0.22, 0.61, 0.36, 1) forwards;
}
.return-beam-glow {
  --beam-len: 28;
  stroke: var(--return-color);
  stroke-width: 4.8;
  opacity: 0.78;
}
.return-beam-core {
  --beam-len: 12;
  stroke: #ffffff;
  stroke-width: 2.1;
  opacity: 0.98;
}
.return-halo {
  fill: var(--return-color);
  opacity: 0.68;
}
.return-core {
  fill: #ffffff;
}

/* 端点光环、实心核与动态波纹 */
.signal-end-ring {
  fill: color-mix(in srgb, var(--wire-color) 18%, transparent);
  stroke: var(--wire-color);
  stroke-width: 0.9;
  opacity: 0.45;
  transition: opacity 0.2s ease, r 0.2s ease;
}
.wire-selected .signal-end-ring,
.wire-hovered .signal-end-ring,
.wire-polling .signal-end-ring,
.wire-returning .signal-end-ring {
  opacity: 0.92;
}
.signal-end {
  fill: color-mix(in srgb, var(--wire-color) 60%, #ffffff);
  transition: r 0.2s ease;
}
.wire-stale .signal-end { fill: var(--wire-muted); opacity: 0.6; }
.wire-stale .signal-end-ring { opacity: 0.22; }
.wire-selected .signal-end,
.wire-hovered .signal-end,
.wire-alert-active .signal-end,
.wire-polling .signal-end {
  filter: drop-shadow(0 0 5px var(--wire-color));
}
.signal-active {
  fill: none;
  stroke: var(--wire-color);
  stroke-width: 1.4;
}

.end-poll-ping {
  fill: none;
  stroke: var(--wire-color);
  stroke-width: 1.6;
  transform-box: fill-box;
  transform-origin: center;
  animation: endpoint-ping 1.05s cubic-bezier(0.18, 0.72, 0.32, 1) infinite;
}
.end-return-ripple {
  fill: none;
  stroke: var(--return-color);
  stroke-width: 2;
  transform-box: fill-box;
  transform-origin: center;
  animation: endpoint-ripple 0.68s cubic-bezier(0.16, 0.84, 0.32, 1) forwards;
}

.wire-label {
  fill: color-mix(in srgb, var(--wire-color) 85%, #ffffff);
  stroke: #0b1420;
  stroke-width: 3.4px;
  stroke-linejoin: round;
  paint-order: stroke;
  text-anchor: middle;
  font-size: 11px;
  font-weight: 560;
  font-variant-numeric: tabular-nums;
  transition: opacity 0.2s ease;
}
.wire-stale .wire-label { fill: var(--wire-muted); }
.wire-polling .wire-label,
.wire-hovered .wire-label,
.wire-selected .wire-label { fill: #f2fbff; }

/* 中心“本机采集”能量核心 */
.source-aura {
  transform-box: fill-box;
  transform-origin: center;
  opacity: 0.72;
  transition: opacity 0.3s ease;
}
.source-polling .source-aura { opacity: 1; }
.source-ring {
  fill: none;
  stroke: var(--wire-blue);
  transform-box: fill-box;
  transform-origin: center;
}
.source-orbit {
  stroke-width: 1;
  stroke-dasharray: 2.5 5.2;
  opacity: 0.38;
}
.source-arc {
  stroke-width: 1.35;
  stroke-dasharray: 22 14 8 14;
  stroke-linecap: round;
  opacity: 0.48;
}
.source-inner-ring {
  stroke-width: 1.1;
  opacity: 0.52;
}
.source-heart {
  transform-box: fill-box;
  transform-origin: center;
}
.source-moving .source-orbit {
  animation: orbit-cw 22s linear infinite;
}
.source-moving .source-arc {
  animation: orbit-ccw 11s linear infinite;
}
.source-moving .source-inner-ring {
  animation: core-breathe 3.2s ease-in-out infinite;
}
.source-moving .source-aura {
  animation: aura-breathe 3.6s ease-in-out infinite;
}
.source-moving.source-polling .source-orbit {
  opacity: 0.72;
  animation-duration: 7s;
}
.source-moving.source-polling .source-arc {
  opacity: 0.85;
  stroke: var(--wire-ice);
  animation-duration: 3.6s;
}
.source-moving.source-polling .source-heart {
  animation: heart-pulse 0.85s ease-in-out infinite;
}
.source-radar-wave {
  fill: none;
  stroke: var(--wire-blue);
  stroke-width: 1.4;
  transform-box: fill-box;
  transform-origin: center;
  animation: radar-emit 1.35s cubic-bezier(0.16, 0.78, 0.32, 1) infinite;
}
.source-radar-wave-delay {
  animation-delay: -0.675s;
}
.source-absorb-ring {
  fill: none;
  stroke: #b8fff0;
  stroke-width: 1.8;
  transform-box: fill-box;
  transform-origin: center;
  animation: core-absorb 0.55s ease-out infinite;
}

.topology-source {
  grid-column: 2;
  position: relative;
  justify-self: center;
  align-self: center;
  color: var(--wire-ice);
  white-space: nowrap;
  font-size: 12px;
  font-weight: 650;
  letter-spacing: 0.03em;
  text-shadow: 0 0 10px rgba(117, 218, 255, 0.35);
}
.topology-source-label { position: absolute; top: 31px; left: 50%; transform: translateX(-50%); }
.topology-pin { position: absolute; top: 50%; left: 0; width: 0; height: 0; }
.topology-destinations { display: flex; flex-direction: column; min-width: 0; }
.topology-destinations h3 { margin: 0 0 3px; padding-inline: 9px; color: var(--wire-muted); font-size: 11px; font-weight: 550; }
.topology-servers { grid-column: 1; text-align: right; }
.topology-sites { grid-column: 3; }

/* 节点卡片与采集态/回传态反馈 */
.topology-node {
  position: relative;
  display: grid;
  flex: 0 0 auto;
  align-content: center;
  min-height: 44px;
  width: 100%;
  padding: 4px 9px;
  text-align: inherit;
  font: inherit;
  color: inherit;
  border: 0;
  border-bottom: 1px solid #24415365;
  background: transparent;
  overflow: hidden;
  cursor: pointer;
  transition: background-color 0.2s ease, box-shadow 0.2s ease;
}
.topology-node:last-child { border-bottom: 0; }
.topology-servers .topology-node { justify-items: end; }
.topology-servers :is(.topology-identity, .topology-resources, .topology-node-info) { justify-content: end; }
.topology-servers .topology-pin { left: 100%; }
.topology-site { min-height: 36px; }
.topology-site .topology-node-info { margin-top: 0; }
.topology-identity { display: flex; align-items: baseline; flex-wrap: wrap; gap: 0 6px; }

.topology-node:hover,
.topology-node[aria-pressed="true"] {
  background: color-mix(in srgb, var(--signal) 13%, transparent);
}
.topology-node[aria-pressed="true"] {
  box-shadow: inset 2px 0 var(--signal);
}
.topology-servers .topology-node[aria-pressed="true"] {
  box-shadow: inset -2px 0 var(--signal);
}
.topology-node:focus-visible { outline: 2px solid var(--signal); outline-offset: -2px; }

/* 正在采集时的节点脉冲边框与扫描底光 */
.topology-node[data-active-poll] {
  background: linear-gradient(
    90deg,
    color-mix(in srgb, var(--signal) 16%, transparent),
    color-mix(in srgb, var(--signal) 4%, transparent) 65%,
    transparent
  );
  box-shadow: inset 2px 0 var(--signal);
}
.topology-servers .topology-node[data-active-poll] {
  background: linear-gradient(
    270deg,
    color-mix(in srgb, var(--signal) 16%, transparent),
    color-mix(in srgb, var(--signal) 4%, transparent) 65%,
    transparent
  );
  box-shadow: inset -2px 0 var(--signal);
}
.topology-node[data-active-poll]::after {
  content: "";
  position: absolute;
  inset: 0;
  pointer-events: none;
  background: linear-gradient(
    105deg,
    transparent 24%,
    color-mix(in srgb, var(--signal) 22%, transparent) 50%,
    transparent 76%
  );
  transform: translateX(-110%);
  animation: node-scan 1.15s ease-in-out infinite;
}

/* 采集完成回传时的卡片扫光反馈 */
.topology-node[data-collecting-result]::before {
  content: "";
  position: absolute;
  inset: 0;
  pointer-events: none;
  background: linear-gradient(
    110deg,
    transparent 18%,
    color-mix(in srgb, var(--signal) 30%, rgba(255, 255, 255, 0.35)) 50%,
    transparent 82%
  );
  transform: translateX(-120%);
  animation: node-shimmer 0.78s cubic-bezier(0.22, 0.61, 0.36, 1) forwards;
}
.topology-node[data-collecting-result] strong {
  text-shadow: 0 0 10px color-mix(in srgb, var(--signal) 78%, #ffffff);
}

.topology-node strong { color: color-mix(in srgb, var(--signal) 78%, var(--console-ink)); font-size: 14px; font-weight: 620; line-height: 1.25; overflow-wrap: anywhere; transition: text-shadow 0.25s ease; }
.topology-node-info, .topology-node small, .topology-status { color: var(--wire-muted); font-size: 12px; overflow-wrap: anywhere; }
.topology-node-info { display: flex; flex-wrap: wrap; gap: 0 0.55em; margin-top: 2px; }
.topology-site .topology-status { color: var(--wire-mint); line-height: 1.15; font-variant-numeric: tabular-nums; }
.topology-node.node-warn .topology-status { color: var(--wire-amber); }
.topology-node.node-error .topology-status, .topology-node.node-auth_expired .topology-status { color: var(--wire-red); }
.topology-node.node-stale .topology-status { color: var(--wire-muted); }
.topology-resources { display: flex; flex-wrap: wrap; gap: 3px 7px; margin-top: 3px; }
.topology-resource { --resource-color: var(--console-resource-ok); display: grid; grid-template-columns: auto auto; gap: 0 4px; white-space: nowrap; color: var(--console-muted); font-size: 11px; font-variant-numeric: tabular-nums; }
.topology-resource[data-resource-level="warn"] { --resource-color: var(--console-resource-warn); }
.topology-resource[data-resource-level="error"] { --resource-color: var(--console-resource-error); }
.topology-resource[data-resource-level="missing"] { --resource-color: var(--console-muted); }
.topology-resource b { color: var(--resource-color); font-weight: 600; }
.topology-resource i { grid-column: 1 / -1; height: 2px; border-radius: 1px; background: linear-gradient(90deg, var(--resource-color) var(--usage), var(--console-line) var(--usage)); }

/* 动画关键帧 */
@keyframes dash-march {
  from { stroke-dashoffset: 0; }
  to { stroke-dashoffset: -16; }
}
@keyframes ambient-cruise {
  0% { stroke-dashoffset: var(--beam-len); opacity: 0; }
  12% { opacity: 0.92; }
  84% { opacity: 0.92; }
  100% { stroke-dashoffset: -100; opacity: 0; }
}
@keyframes beam-outbound {
  0% { stroke-dashoffset: var(--beam-len); opacity: 0.25; }
  10% { opacity: 1; }
  90% { opacity: 1; }
  100% { stroke-dashoffset: calc(var(--beam-len) - 100); opacity: 0.25; }
}
@keyframes beam-outbound-exit {
  0% { stroke-dashoffset: var(--beam-len); opacity: 0; }
  15% { opacity: 0.95; }
  82% { opacity: 0.95; }
  100% { stroke-dashoffset: -100; opacity: 0; }
}
@keyframes beam-inbound {
  0% { stroke-dashoffset: -100; opacity: 0.35; }
  14% { opacity: 1; }
  88% { opacity: 1; }
  100% { stroke-dashoffset: 0; opacity: 0; }
}
@keyframes return-fade {
  0%, 72% { opacity: 1; }
  100% { opacity: 0; }
}
@keyframes rail-surge {
  0%, 100% { opacity: 0.18; }
  50% { opacity: 0.38; }
}
@keyframes alert-breathe {
  0%, 100% { opacity: 0.22; }
  50% { opacity: 0.62; }
}
@keyframes endpoint-ping {
  0% { transform: scale(1); opacity: 0.9; }
  100% { transform: scale(3.4); opacity: 0; }
}
@keyframes endpoint-ripple {
  0% { transform: scale(1); opacity: 0.95; }
  100% { transform: scale(4.2); opacity: 0; }
}
@keyframes orbit-cw {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}
@keyframes orbit-ccw {
  from { transform: rotate(360deg); }
  to { transform: rotate(0deg); }
}
@keyframes core-breathe {
  0%, 100% { transform: scale(0.92); opacity: 0.34; }
  50% { transform: scale(1.08); opacity: 0.68; }
}
@keyframes aura-breathe {
  0%, 100% { transform: scale(0.92); opacity: 0.56; }
  50% { transform: scale(1.08); opacity: 0.88; }
}
@keyframes heart-pulse {
  0%, 100% { transform: scale(1); }
  50% { transform: scale(1.22); }
}
@keyframes radar-emit {
  0% { transform: scale(0.9); opacity: 0.72; }
  100% { transform: scale(3.3); opacity: 0; }
}
@keyframes core-absorb {
  0% { transform: scale(1.55); opacity: 0; }
  35% { opacity: 0.85; }
  100% { transform: scale(0.55); opacity: 0; }
}
@keyframes node-scan {
  0% { transform: translateX(-110%); }
  100% { transform: translateX(110%); }
}
@keyframes node-shimmer {
  0% { transform: translateX(-120%); opacity: 0.9; }
  100% { transform: translateX(120%); opacity: 0; }
}

@container (max-width: 535px) {
  .topology-stage { grid-template-columns: minmax(0, 1fr) 50px minmax(0, 1fr); padding-inline: 5px; }
  .topology-node, .topology-destinations h3 { padding-inline: 7px; }
  .topology-resources { gap: 3px 5px; }
}
@media (width < 980px), (height < 820px) {
  .topology-scroll { overscroll-behavior: auto; }
}
@media (prefers-reduced-motion: reduce) {
  .topology-node[data-collecting-result] strong { text-shadow: none; }
  .topology-node[data-active-poll]::after,
  .topology-node[data-collecting-result]::before { display: none; }
}
</style>
