import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

let server, useSelectedHistory;
before(async () => {
  globalThis.window = {
    setTimeout, clearTimeout,
    __TAURI_INTERNALS__: {
      invoke: async () => ({ base_url: "http://127.0.0.1:18776", ws_url: "ws://127.0.0.1:18776/ws", token: "fixture" }),
    },
  };
  server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)), configFile: false,
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true }, logLevel: "silent",
  });
  ({ useSelectedHistory } = await server.ssrLoadModule("/src/services/selectedHistory.ts"));
});
after(() => server.close());

const base = Math.floor(Date.now() / 1000);
const point = (offset, numeric_value, status = "ok") => ({ recorded_at: base + offset, numeric_value, status });
function observation(offset, value, { moduleId = "server", metricKey = "latency", status = "ok",
  metricStatus = "ok", fingerprint, collection } = {}) {
  return {
    module_id: moduleId, status, updated_at: base + offset, poll_interval_sec: 60,
    summary: { alert_fingerprint: fingerprint }, detail: { collection, metrics: [{
      key: metricKey, numeric_value: value, status: metricStatus, value: "display",
    }] },
  };
}
function mockHistory(t) {
  const calls = [];
  t.mock.method(globalThis, "fetch", (url, { signal }) => new Promise(resolve => {
    calls.push({ url, signal, rows: (rows) => resolve(Response.json({ points: rows })),
      fail: () => resolve(new Response(null, { status: 503 })) });
  }));
  return calls;
}
const tick = () => new Promise(resolve => setImmediate(resolve));

test("one baseline plus incremental committed observations match the 24h curve", async (t) => {
  let clock = base;
  t.mock.method(Date, "now", () => clock * 1000);
  const calls = mockHistory(t);
  const view = useSelectedHistory();
  const read = view.select("server", "latency");
  view.select("server", "latency");
  await tick();
  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /history\/server\?metric_key=latency&hours=24$/);
  view.observe(observation(0, 12), "first");
  calls[0].rows([point(-86400, 4), point(-60, 1), point(-60, 3), point(0, 12)]);
  await read;
  clock += 60;
  view.observe(observation(60, 0), "second");
  view.observe(observation(60, 0), "second");
  view.observe(observation(60, 5), "manual-same-second");
  view.observe(observation(90, 10), undefined); // reminder dismissal changes the snapshot only
  view.observe(observation(120, 13, { status: "error", metricStatus: "warn" }), "partial-server");
  view.observe(observation(180, 13, { status: "error", fingerprint: "poll_exception" }), "reused-metrics");
  view.observe(observation(240, 14, { status: "auth_expired" }), "auth");
  view.observe(observation(300, null, { status: "warn", metricStatus: "stale" }), "balance-last-valid");
  view.observe(observation(360, 42, { collection: { restored: true } }), "restored");
  assert.deepEqual(view.points.value, [point(-60, 3), point(0, 12), point(60, 5), point(120, 13, "warn")]);
  assert.equal(calls.length, 1);
  view.clear();
  assert.deepEqual(view.points.value, []);
});

test("reconnect reads a fresh SQL window, preserving frames newer than the query", async (t) => {
  const calls = mockHistory(t);
  const view = useSelectedHistory();
  const beforeDisconnect = view.select("server", "latency");
  await tick();
  const afterReconnect = view.reload();
  await tick();
  assert.equal(calls[0].signal.aborted, true);
  view.observe(observation(30, 9), "resume");
  calls[1].rows([point(-120, 1), point(-60, 2), point(0, 3)]);
  await afterReconnect;
  calls[0].rows([point(-120, 1)]);
  await beforeDisconnect;
  assert.deepEqual(view.points.value, [point(-120, 1), point(-60, 2), point(0, 3), point(30, 9)]);

  const other = view.select("other", "cpu");
  await tick();
  view.observe(observation(60, 10), "other-module");
  assert.deepEqual(view.points.value, []);
  view.clear(); // hidden while REST is in flight
  calls[2].rows([point(45, 50)]);
  await other;
  assert.deepEqual(view.points.value, []);
  assert.equal(view.loading.value, false);
});

test("empty and failed baselines, partial commits and a missed interval recover from SQL", async (t) => {
  const calls = mockHistory(t);
  const view = useSelectedHistory();
  const initial = view.select("server", "latency");
  await tick();
  calls[0].rows([]);
  await initial;
  await view.select("server", "latency");
  assert.equal(calls.length, 1);
  view.observe(observation(0, 0), "zero");
  const failure = view.observe(observation(30, 999, { collection: { persistence_error: "save failed" } }), "uncertain");
  await tick();
  assert.deepEqual(view.points.value, [point(0, 0)]);
  calls[1].fail();
  await failure;
  const retry = view.observe(observation(60, 10), "next");
  await tick();
  // The uncertain write actually committed before its later snapshot save failed.
  calls[2].rows([point(0, 0), point(30, 999), point(60, 10)]);
  await retry;
  const gap = view.observe(observation(300, 14), "after-gap");
  await tick();
  calls[3].rows([point(0, 0), point(30, 999), point(60, 10), point(180, 12), point(300, 14)]);
  await gap;
  assert.deepEqual(view.points.value, [point(0, 0), point(30, 999), point(60, 10), point(180, 12), point(300, 14)]);
});
