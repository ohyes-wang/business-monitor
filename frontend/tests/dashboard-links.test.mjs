import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import vue from "@vitejs/plugin-vue";
import { createServer } from "vite";
import { createSSRApp, h } from "vue";
import { renderToString } from "vue/server-renderer";

let server;
before(async () => {
  globalThis.window = {
    setTimeout, clearTimeout,
    __TAURI_INTERNALS__: {
      invoke: async () => ({ base_url: "http://127.0.0.1:18776", ws_url: "ws://127.0.0.1:18776/ws", token: "fixture" }),
    },
  };
  server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)), configFile: false, plugins: [vue()],
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true }, logLevel: "silent",
  });
});
after(async () => server.close());

test("overlapping opens, hide and late callbacks leave exactly one current connection", async (t) => {
  const sockets = [];
  class Socket {
    static CONNECTING = 0;
    static OPEN = 1;
    readyState = 0;
    constructor() { sockets.push(this); }
    close() { this.readyState = 3; }
  }
  const original = globalThis.WebSocket;
  globalThis.WebSocket = Socket;
  t.after(() => { globalThis.WebSocket = original; });
  const { WsChannelClient } = await server.ssrLoadModule("/src/services/client.ts");
  const states = [], messages = [];
  const client = new WsChannelClient("detail", (msg) => messages.push(msg), (state) => states.push(state));
  const pending = client.connect();
  assert.equal(pending, client.connect());
  client.disconnect();
  await Promise.all([pending, client.connect()]);
  assert.equal(sockets.length, 1);
  client.disconnect();
  await client.connect();
  sockets[1].readyState = Socket.OPEN;
  sockets[1].onopen();
  sockets[0].onmessage({ data: '{"type":"pong"}' });
  sockets[0].onclose();
  assert.equal(states.at(-1), "connected");
  assert.deepEqual(messages, []);
  client.disconnect();
  assert.ok(sockets.every(s => s.readyState === 3));
});

const now = Math.floor(Date.now() / 1000);
const point = (age, numeric_value = 8) => ({ recorded_at: now - age, numeric_value, status: "ok" });
const module = {
  module_id: "sample", category: "agency", name: "Sample", status: "ok", updated_at: now,
  poll_interval_sec: 180, summary: {}, detail: { metrics: [{ key: "balance", label: "余额", numeric_value: 8, unit: "元", status: "ok" }] },
};

test("failed and reconnected histories refill the visible window and deduplicate samples", async (t) => {
  let requests = 0;
  const fetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = fetch; });
  globalThis.fetch = async () => {
    requests++;
    if (requests === 1) throw Error("offline");
    const points = requests === 2 ? [point(60), point(0)] : [point(60), point(30), point(0)];
    return Response.json({ points });
  };
  const { useAgencyHistory } = await server.ssrLoadModule("/src/services/agencyHistory.ts");
  const history = useAgencyHistory();
  async function sync() {
    history.sync(module, ["balance"], 24);
    await new Promise(resolve => setImmediate(resolve));
  }
  await sync();
  await sync();
  await sync();
  assert.equal(requests, 2);
  assert.deepEqual(history.read("sample", "balance").map(p => p.recorded_at), [now - 60, now]);
  history.invalidate();
  await sync();
  assert.equal(requests, 3);
  assert.deepEqual(history.read("sample", "balance").map(p => p.recorded_at), [now - 60, now - 30, now]);
  history.clear();
});

test("ledger leaves downtime and missing samples blank and renders isolated points", async () => {
  const { default: AgencyLedger } = await server.ssrLoadModule("/src/components/AgencyLedger.vue");
  const app = createSSRApp(() => h(AgencyLedger, {
    modules: [module], active: true, selectedModuleId: null, choices: [],
    readHistory: () => [point(4000), point(3800), point(600), point(400, null), point(100)],
  }));
  const html = await renderToString(app);
  assert.equal(html.match(/<polyline\b/g)?.length, 1);
  assert.equal(html.match(/<polygon\b/g)?.length, 1);
  assert.equal(html.match(/<circle\b/g)?.length, 2);
});

test("an external agency can declare trend roles and drawer KPIs without platform aliases", async () => {
  const { getAgencyTrendSeries, agencyTrendHistory } = await server.ssrLoadModule("/src/services/agencyTrend.ts");
  const { drawerKpis } = await server.ssrLoadModule("/src/services/moduleDrawer.ts");
  const metric = (key, label, value, unit) => ({ key, label, numeric_value: value, value: String(value), unit, status: "ok" });
  const metrics = [
    metric("balance", "旧余额", 99, "元"),
    metric("partner_cash", "已清算", 3.5, "CNY"),
    metric("partner_members", "新签", 6, "人"),
    metric("pending_calls", "客户联系", 1, "人"),
    metric("first_pool", "分组一", 2, "条"),
    metric("second_pool", "分组二", 3, "条"),
  ];
  const external = {
    ...module, module_id: "external-2", actions: [],
    detail: {
      metrics, chart_series_keys: [], business_metrics: { need_visit: "pending_calls" },
      trend_series: { balance: "partner_cash", registrations: "partner_members", followups: "pending_calls", expiring: ["first_pool", "second_pool"] },
    },
  };
  const trend = getAgencyTrendSeries(external, ["registrations", "followups", "expiring", "volume"]);
  assert.deepEqual(trend.map(series => series.keys), [["partner_cash"], ["partner_members"], ["first_pool", "second_pool"], ["pending_calls"]]);
  assert.equal(trend[0].unit, "元");
  assert.equal(trend[0].label, "已清算");
  assert.deepEqual(agencyTrendHistory(trend[2], (key) => key === "first_pool" ? [point(10, 2), point(0, 4)] : [point(10, 3)]),
    [point(10, 5), { ...point(0, null), status: "stale" }]);
  assert.deepEqual(drawerKpis(external, metrics).slice(0, 3).map(metric => [metric.key, metric.status]), [
    ["partner_cash", "ok"], ["partner_members", "ok"], ["pending_calls", "warn"],
  ]);
  assert.deepEqual(getAgencyTrendSeries({ ...external, detail: { ...external.detail, trend_series: {} } }, []), []);
  const mixed = { ...external.detail, trend_series: { expiring: ["first_pool", "partner_cash"] } };
  assert.deepEqual(getAgencyTrendSeries({ ...external, detail: mixed }, ["expiring"]), []);
});
