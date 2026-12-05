<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { apiFetch } from "../services/client";
import type { ModuleSnapshot } from "../types/contract";

type Category = "server" | "website" | "agency" | "custom";
type Params = Record<string, unknown>;
interface ModuleDraft {
  module_id: string;
  type: string;
  name: string;
  category: Category;
  enabled: boolean;
  poll_interval_sec: number;
  timeout_sec: number;
  parent_server_id?: string | null;
  export_metric_keys: string[];
  params: Params;
}
interface PluginFile { filename: string; types: string[] }
interface PluginType { type: string; category: Category | null; label: string }
interface SetupData { revision: string; modules: ModuleDraft[]; plugins: PluginFile[]; builtins: PluginType[] }
interface Field { path: string; label: string; kind?: "number" | "checkbox" | "status" | "scheme"; min?: number; max?: number }

const props = defineProps<{ visible: boolean }>();
const emit = defineEmits<{ close: [] }>();
const base = "/api/v1/setup";
const dialog = ref<HTMLDialogElement>();
const inventory = ref<SetupData>();
const view = ref<"modules" | "files" | "demos">("modules");
const demoType = ref("website");
const demoCategory = ref<Category>("server");
const demoSnapshot = ref<ModuleSnapshot>();
const demoError = ref("");
const demoLoading = ref(false);
const draft = ref<ModuleDraft>();
const editing = ref(false);
const busy = ref(false);
const pending = ref(false);
const error = ref("");
const status = ref("");
const exportKeys = ref("");
const file = ref<File>();
const trusted = ref(false);
const useJson = ref(false);
const rawParams = ref("");
const categories: Record<Category, string> = { website: "网站", server: "服务器", agency: "代理平台", custom: "自定义" };
const availableTypes = computed<PluginType[]>(() => [
  ...inventory.value?.builtins ?? [],
  ...inventory.value?.plugins.flatMap((plugin) => plugin.types.map((type) => ({
    type, label: type, category: null,
  }))) ?? [],
]);
const servers = computed(() => inventory.value?.modules.filter((m) => m.category === "server") ?? []);
const demoTypes = computed(() => {
  const types = [...availableTypes.value];
  for (const module of inventory.value?.modules ?? []) {
    if (!types.some((item) => item.type === module.type)) {
      types.push({ type: module.type, label: module.type, category: null });
    }
  }
  return types;
});
const selectedDemo = computed(() => demoTypes.value.find((item) => item.type === demoType.value));
const resolvedDemoCategory = computed(() => selectedDemo.value?.category ?? demoCategory.value);

function viewDemo(type: string, category?: Category) {
  demoType.value = type;
  if (category) demoCategory.value = category;
  view.value = "demos";
}

watch([() => props.visible, view, demoType, resolvedDemoCategory], async ([visible, page, type, category], _, cleanup) => {
  if (!visible || page !== "demos") return;
  const abort = new AbortController();
  cleanup(() => abort.abort());
  demoLoading.value = true;
  demoError.value = "";
  demoSnapshot.value = undefined;
  try {
    const route = base + "/demo/" + encodeURIComponent(type) + "?category=" + encodeURIComponent(category);
    const result = await apiFetch<ModuleSnapshot>(route, { signal: abort.signal });
    if (!abort.signal.aborted) demoSnapshot.value = result;
  } catch (cause) {
    if (!abort.signal.aborted) demoError.value = message(cause);
  } finally {
    if (!abort.signal.aborted) demoLoading.value = false;
  }
});


function get(path: string): unknown {
  return path.split(".").reduce<unknown>((part, key) => (part as Params | undefined)?.[key], draft.value?.params);
}

function set(path: string, value: unknown) {
  if (!draft.value) return;
  const parts = path.split(".");
  const name = parts.pop()!;
  let target = draft.value.params;
  for (const part of parts) {
    const current = target[part];
    if (!current || typeof current !== "object" || Array.isArray(current)) target[part] = {};
    target = target[part] as Params;
  }
  if (value === undefined) delete target[name];
  else target[name] = value;
}

const fields = computed<Field[]>(() => {
  const url = { path: "url", label: "监控 URL" };
  if (draft.value?.type === "website") return [
    url, { path: "keyword", label: "响应关键词" }, { path: "expected_status", label: "预期状态码（逗号分隔）", kind: "status" },
    { path: "follow_redirects", label: "跟随重定向", kind: "checkbox" }, { path: "check_ssl", label: "检查证书", kind: "checkbox" },
    { path: "ssl_warn_days", label: "证书提前预警天数", kind: "number", min: 0 },
  ];
  if (draft.value?.type === "https_probe") return [url, { path: "timeout_sec", label: "HTTPS 探测超时（秒）", kind: "number", min: 0.1 }];
  if (draft.value?.type === "agency_demo") return [{ path: "endpoint_url", label: "经营接口 URL" }];
  if (draft.value?.type !== "server_node") return [];
  const ssh = get("probe.source") === "ssh";
  const result: Field[] = [
    ssh ? { path: "probe.ssh_alias", label: "OpenSSH 主机别名" } : { path: "probe.url", label: "HTTP 探针 URL" },
    { path: "probe.timeout_sec", label: "采集超时（秒）", kind: "number", min: 0.1 },
    { path: "probe.cpu_warn", label: "CPU 预警阈值（%）", kind: "number", min: 0, max: 100 },
    { path: "probe.mem_warn", label: "内存预警阈值（%）", kind: "number", min: 0, max: 100 },
    { path: "probe.disk_warn", label: "磁盘预警阈值（%）", kind: "number", min: 0, max: 100 },
  ];
  if (!ssh) result.push({ path: "probe.require_auth", label: "要求探针 Token", kind: "checkbox" });
  for (const [path, label] of [["tcp_check", "TCP"], ["proxy_check", "代理"]]) {
    result.push({ path: path + ".enabled", label: "启用" + label + "拨测", kind: "checkbox" });
    if (get(path + ".enabled")) result.push(
      { path: path + ".host", label: label + "主机" },
      { path: path + ".port", label: label + "端口", kind: "number", min: 1, max: 65535 },
      { path: path + ".timeout_sec", label: label + "超时（秒）", kind: "number", min: 0.1 },
    );
  }
  if (get("proxy_check.enabled")) result.push(
    { path: "proxy_check.protocol", label: "代理协议", kind: "scheme" },
    { path: "proxy_check.username", label: "代理用户名" },
    { path: "proxy_check.test_url", label: "代理测试 URL" },
    { path: "proxy_check.latency_warn_ms", label: "延迟预警（毫秒）", kind: "number", min: 0 },
    { path: "proxy_check.expected_status", label: "代理预期状态码", kind: "status" },
  );
  return result;
});

function fieldValue(field: Field): string {
  const value = get(field.path);
  return Array.isArray(value) ? value.join(", ") : String(value ?? "");
}

function setField(field: Field, event: Event) {
  const input = event.target as HTMLInputElement;
  if (field.kind === "checkbox") set(field.path, input.checked);
  else if (field.kind === "number") set(field.path, input.value === "" ? undefined : Number(input.value));
  else if (field.kind === "status") {
    const codes = input.value.split(/[,，\s]+/).filter(Boolean).map(Number);
    set(field.path, codes.length ? codes : undefined);
  } else set(field.path, input.value.trim() || undefined);
}

function message(cause: unknown): string {
  const text = cause instanceof Error ? cause.message : String(cause);
  try {
    const detail: unknown = JSON.parse(text.replace(/^HTTP \d+: /, "")).detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) return "请检查实例 ID、名称和数值范围。";
  } catch { /* transport failures have no JSON body */ }
  return "操作失败，请确认本机后端已连接后再试。";
}

async function refresh() {
  inventory.value = await apiFetch<SetupData>(base);
}

async function perform(operation: () => Promise<void>) {
  busy.value = true;
  error.value = "";
  status.value = "";
  try { await operation(); }
  catch (cause) { error.value = message(cause); }
  finally { busy.value = false; }
}

function defaults(type: string) {
  if (type === "website") return { expected_status: [200], follow_redirects: true, check_ssl: true };
  if (type === "server_node") return { probe: { source: "ssh", timeout_sec: 8 } };
  return {};
}

function begin(module?: ModuleDraft, type = "website") {
  const entry = availableTypes.value.find((item) => item.type === type);
  editing.value = Boolean(module);
  draft.value = module ? JSON.parse(JSON.stringify(module)) as ModuleDraft : {
    type, module_id: "", name: "", category: entry?.category ?? "custom", enabled: true,
    poll_interval_sec: 60, timeout_sec: 15, parent_server_id: null, export_metric_keys: [], params: defaults(type),
  };
  draft.value.enabled ??= true;
  draft.value.poll_interval_sec ??= 60;
  draft.value.timeout_sec ??= 15;
  draft.value.params ??= {};
  exportKeys.value = (draft.value.export_metric_keys ?? []).join(", ");
  rawParams.value = JSON.stringify(draft.value.params, null, 2);
  useJson.value = fields.value.length === 0;
  error.value = "";
  view.value = "modules";
}

function chooseType(event: Event) {
  const current = draft.value;
  begin(undefined, (event.target as HTMLSelectElement).value);
  if (!current || !draft.value) return;
  draft.value.module_id = current.module_id;
  draft.value.name = current.name;
  draft.value.enabled = current.enabled;
  draft.value.poll_interval_sec = current.poll_interval_sec;
  draft.value.timeout_sec = current.timeout_sec;
}

function setJson(active: boolean) {
  if (!draft.value) return;
  if (active) rawParams.value = JSON.stringify(draft.value.params, null, 2);
  else {
    try { draft.value.params = parseJson(); }
    catch { error.value = "请输入有效的 JSON 参数对象。"; return; }
  }
  error.value = "";
  useJson.value = active;
}

function parseJson(): Params {
  const parsed: unknown = JSON.parse(rawParams.value);
  if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") throw new Error("Invalid object");
  return parsed as Params;
}

async function save() {
  if (!draft.value || !inventory.value) return;
  const item = draft.value;
  try { if (useJson.value) item.params = parseJson(); }
  catch { error.value = "请输入有效的 JSON 参数对象。"; return; }
  const keys = exportKeys.value.split(/[,，\s]+/).filter(Boolean);
  const revision = inventory.value.revision;
  await perform(async () => {
    await apiFetch(base + "/modules" + (editing.value ? "/" + encodeURIComponent(item.module_id) : ""), {
      method: editing.value ? "PUT" : "POST",
      body: JSON.stringify({ ...item, export_metric_keys: [...new Set(keys)], revision }),
    });
    pending.value = true;
    draft.value = undefined;
    await refresh();
    status.value = "实例已保存，重启应用后生效。";
  });
}

function removeInstance(module: ModuleDraft) {
  if (!inventory.value || !window.confirm("删除实例「" + module.name + "」的配置？已有历史和凭据会保留。")) return;
  const revision = inventory.value.revision;
  return perform(async () => {
    await apiFetch(base + "/modules/" + encodeURIComponent(module.module_id) + "?revision=" + encodeURIComponent(revision), { method: "DELETE" });
    pending.value = true;
    draft.value = undefined;
    await refresh();
    status.value = "实例已删除，重启应用后停止采集。";
  });
}

function chooseFile(event: Event) {
  file.value = (event.target as HTMLInputElement).files?.[0];
  trusted.value = false;
}

function addFile() {
  const item = file.value;
  if (!item || !trusted.value) return;
  if (item.size > 262144) { error.value = "插件文件最多 256 KiB。"; return; }
  return perform(async () => {
    const plugin = await apiFetch<PluginFile>(base + "/plugins", {
      method: "POST",
      body: JSON.stringify({ filename: item.name, source: await item.text(), trusted: true }),
    });
    pending.value = true;
    await refresh();
    file.value = undefined;
    trusted.value = false;
    begin(undefined, plugin.types[0]);
    status.value = "已导入 " + plugin.filename + "。填写并保存实例后再重启。";
  });
}

function removeFile(plugin: PluginFile) {
  if (!window.confirm("从插件目录删除「" + plugin.filename + "」？")) return;
  return perform(async () => {
    await apiFetch(base + "/plugins/" + encodeURIComponent(plugin.filename), { method: "DELETE" });
    pending.value = true;
    await refresh();
    status.value = "插件文件已删除，重启应用后生效。";
  });
}

function restart() {
  return perform(async () => { await invoke("restart_monitor"); });
}

watch(() => props.visible, async (visible) => {
  await nextTick();
  if (visible && !dialog.value?.open) {
    dialog.value?.showModal();
    await perform(refresh);
  } else if (!visible) dialog.value?.close();
});
</script>

<template>
  <dialog id="plugin-manager-dialog" ref="dialog" class="console-modal plugin-manager" aria-labelledby="plugin-manager-title" @close="emit('close')">
    <header class="manager-header">
      <h2 id="plugin-manager-title">插件与监控配置</h2>
      <button type="button" class="btn btn-secondary" @click="dialog?.close()">关闭</button>
    </header>
    <nav aria-label="配置页面">
      <button class="btn btn-secondary" :aria-pressed="view === 'modules'" @click="view = 'modules'">监控实例</button>
      <button class="btn btn-secondary" :aria-pressed="view === 'files'" @click="view = 'files'">外部插件</button>
      <button class="btn btn-secondary" :aria-pressed="view === 'demos'" @click="view = 'demos'">插件演示</button>
      <button class="btn btn-secondary" :disabled="busy" @click="perform(refresh)">刷新</button>
    </nav>
    <p v-if="error" role="alert" class="manager-error">{{ error }}</p>
    <p v-if="status" role="status">{{ status }}</p>
    <div v-if="pending" class="pending">
      <span>已保存的变更将在应用重启后生效。</span>
      <button class="btn btn-primary" :disabled="busy" @click="restart">重启并应用</button>
    </div>
    <p v-if="busy && !inventory" role="status">正在读取配置…</p>

    <section v-if="view === 'modules' && inventory">
      <template v-if="!draft">
        <button class="btn btn-primary" :disabled="busy" @click="begin()">添加监控实例</button>
        <ul class="manager-list">
          <li v-for="module in inventory.modules" :key="module.module_id">
            <span><strong>{{ module.name }}</strong><small>{{ module.module_id }} · {{ module.type }} · {{ module.enabled === false ? "已停用" : "已启用" }}</small></span>
            <button class="btn btn-secondary" :disabled="busy" @click="viewDemo(module.type, module.category)">查看演示</button>
            <button class="btn btn-secondary" :disabled="busy" @click="begin(module)">编辑</button>
            <button class="btn btn-secondary" :disabled="busy" @click="removeInstance(module)">删除</button>
          </li>
        </ul>
      </template>
      <form v-else @submit.prevent="save">
        <fieldset :disabled="busy">
          <legend>{{ editing ? "编辑监控实例" : "添加监控实例" }}</legend>
          <div class="manager-grid">
            <label>插件类型
              <select :value="draft.type" :disabled="editing" @change="chooseType">
                <option v-if="!availableTypes.some(item => item.type === draft?.type)" :value="draft.type">{{ draft.type }}</option>
                <option v-for="item in availableTypes" :key="item.type" :value="item.type">{{ item.label }}</option>
              </select>
            </label>
            <label>分类
              <select v-model="draft.category" :disabled="Boolean(availableTypes.find(item => item.type === draft?.type)?.category)">
                <option v-for="(label, key) in categories" :key="key" :value="key">{{ label }}</option>
              </select>
            </label>
            <label>实例 ID<input v-model.trim="draft.module_id" :readonly="editing" required maxlength="80" pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,79}" placeholder="my_website" /></label>
            <label>显示名称<input v-model.trim="draft.name" required maxlength="120" /></label>
            <label>采集周期（秒）<input v-model.number="draft.poll_interval_sec" type="number" min="1" max="86400" required /></label>
            <label>模块总超时（秒）<input v-model.number="draft.timeout_sec" type="number" min="1" max="600" required /></label>
            <label v-if="draft.category === 'website'">所属服务器
              <select v-model="draft.parent_server_id">
                <option :value="null">不分组</option>
                <option v-for="server in servers" :key="server.module_id" :value="server.module_id">{{ server.name }}</option>
              </select>
            </label>
            <label>允许只读 API 导出的指标键<input v-model="exportKeys" placeholder="cpu, memory" /></label>
          </div>
          <label class="manager-check"><input v-model="draft.enabled" type="checkbox" />启用采集</label>
          <div v-if="!useJson" class="manager-grid">
            <label v-if="draft.type === 'server_node'">服务器采集方式
              <select :value="get('probe.source') === 'ssh' ? 'ssh' : 'http'" @change="set('probe.source', ($event.target as HTMLSelectElement).value)">
                <option value="ssh">SSH</option><option value="http">HTTP 轻探针</option>
              </select>
            </label>
            <label v-for="field in fields" :key="field.path" :class="{ 'manager-check': field.kind === 'checkbox' }">
              <template v-if="field.kind === 'checkbox'">
                <input type="checkbox" :checked="Boolean(get(field.path) ?? (field.path === 'follow_redirects' || field.path === 'check_ssl'))" @change="setField(field, $event)" />{{ field.label }}
              </template>
              <template v-else>
                {{ field.label }}
                <select v-if="field.kind === 'scheme'" :value="get(field.path) || 'http'" @change="setField(field, $event)">
                  <option value="http">HTTP</option><option value="socks5">SOCKS5</option><option value="socks5h">SOCKS5（代理端解析 DNS）</option>
                </select>
                <input v-else :type="field.kind === 'number' ? 'number' : 'text'" :step="field.path.endsWith('.port') ? '1' : 'any'" :min="field.min" :max="field.max" :value="fieldValue(field)" @change="setField(field, $event)" />
              </template>
            </label>
          </div>
          <label v-if="fields.length" class="manager-check">
            <input type="checkbox" :checked="useJson" @change="setJson(($event.target as HTMLInputElement).checked)" />编辑完整参数 JSON
          </label>
          <label v-if="useJson">插件参数 JSON<textarea v-model="rawParams" rows="8" spellcheck="false" /></label>
          <p>探针 Token、代理密码等凭据可在重启后的实例详情录入。请勿把凭据填入参数 JSON。</p>
          <div class="manager-actions">
            <button type="submit" class="btn btn-primary">保存实例</button>
            <button type="button" class="btn btn-secondary" @click="draft = undefined">取消</button>
          </div>
        </fieldset>
      </form>
    </section>

    <section v-if="view === 'files' && inventory">
      <form @submit.prevent="addFile">
        <label>导入 Python 插件<input type="file" accept=".py,text/x-python" :disabled="busy" @change="chooseFile" /></label>
        <label class="manager-check"><input v-model="trusted" type="checkbox" :disabled="!file || busy" />我信任此文件。重启后它将以当前用户权限运行。</label>
        <button class="btn btn-primary" :disabled="busy || !file || !trusted">导入并配置实例</button>
      </form>
      <p v-if="!inventory.plugins.length">还没有外部插件。</p>
      <ul class="manager-list">
        <li v-for="plugin in inventory.plugins" :key="plugin.filename">
          <span><strong>{{ plugin.filename }}</strong><small>{{ plugin.types.join(", ") || "无法识别插件类型" }}</small></span>
          <button v-for="type in plugin.types" :key="type" class="btn btn-secondary" :disabled="busy" @click="begin(undefined, type)">添加 {{ type }}</button>
          <button v-for="type in plugin.types" :key="type + '-demo'" class="btn btn-secondary"
            :disabled="busy" @click="viewDemo(type, 'custom')">演示 {{ type }}</button>
          <button class="btn btn-secondary" :disabled="busy" @click="removeFile(plugin)">删除文件</button>
        </li>
      </ul>
    </section>
    <section v-if="view === 'demos' && inventory" aria-labelledby="plugin-demo-title">
      <h3 id="plugin-demo-title">演示数据</h3>
      <p>本地模拟指标。查看演示不会发起采集或写入监控历史。</p>
      <div class="manager-grid">
        <label>演示插件
          <select v-model="demoType">
            <option v-for="item in demoTypes" :key="item.type" :value="item.type">{{ item.label }}</option>
          </select>
        </label>
        <label v-if="!selectedDemo?.category">演示分类
          <select v-model="demoCategory">
            <option v-for="(label, key) in categories" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
      </div>
      <p v-if="demoLoading" role="status">正在读取演示数据…</p>
      <p v-else-if="demoError" role="alert" class="manager-error">{{ demoError }}</p>
      <dl v-else-if="demoSnapshot" class="demo-metrics">
        <div v-for="metric in demoSnapshot.detail.metrics" :key="metric.key">
          <dt>{{ metric.label }}</dt><dd>{{ metric.value }}</dd>
        </div>
      </dl>
    </section>
  </dialog>
</template>

<style scoped>
.plugin-manager { width: min(760px, 94vw); max-height: 90vh; overflow: auto; }
.manager-header, .manager-actions, nav, .pending, .manager-list li { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.manager-header, .pending { justify-content: space-between; }
.manager-header h2 { margin: 0; }
nav { margin: 14px 0; }
nav [aria-pressed="true"] { border-color: var(--console-cyan, #78cde4); }
.pending { margin: 10px 0; padding: 8px; border: 1px solid #395669; border-radius: 5px; }
fieldset { border: 1px solid #395669; border-radius: 6px; margin: 12px 0 0; padding: 12px; }
.manager-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 10px; margin-bottom: 10px; }
label { display: grid; gap: 4px; }
input:not([type="checkbox"]), select, textarea { width: 100%; min-width: 0; padding: 6px; border: 1px solid #496476; border-radius: 4px; background: #132736; color: #edf7fb; font: inherit; }
.manager-check { display: flex; gap: 6px; align-items: center; margin: 8px 0; }
textarea { font-family: Consolas, monospace; }
.manager-error { color: #ffaaa3; }
.manager-list { list-style: none; margin: 8px 0 0; padding: 0; }
.manager-list li { padding: 8px 0; border-bottom: 1px solid #324857; }
.manager-list span { flex: 1; }
.manager-list small { display: block; overflow-wrap: anywhere; }
.demo-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(135px, 1fr)); gap: 8px; margin: 12px 0; }
.demo-metrics > div { padding: 8px 10px; border: 1px solid #395669; border-radius: 5px; background: #132736; }
.demo-metrics dt { font-size: 12px; color: #a9bdcd; }
.demo-metrics dd { margin: 3px 0 0; font-size: 17px; font-weight: 650; }
</style>
