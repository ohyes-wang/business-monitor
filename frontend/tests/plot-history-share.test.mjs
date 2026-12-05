import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

let server, usePlotHistory;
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
  ({ usePlotHistory } = await server.ssrLoadModule("/src/services/plotHistory.ts"));
});
after(async () => server.close());

const wide = { moduleId: "node", keys: ["cpu"], hours: 720, limit: 1024 };
const narrow = { ...wide, limit: 448 };
const points = [
  { recorded_at: 1, numeric_value: 3, status: "ok" },
  { recorded_at: 2, numeric_value: 99, status: "ok" },
  { recorded_at: 50, numeric_value: -4, status: "ok", break_before: true },
  { recorded_at: 51, numeric_value: 6, status: "ok" },
];
const response = (samples = points) => Response.json({ points: samples, sample_count: 43200 });

test("overview and drawer share one highest-precision series, including gaps, extrema and sample count", async (t) => {
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    requests.push(new URL(url).searchParams.get("max_points"));
    return response();
  });
  const history = usePlotHistory();
  await history.sync([narrow, wide], 1);
  await history.sync([narrow], 1);
  await history.sync([wide, narrow], 1);
  assert.deepEqual(requests, ["1024"]);
  assert.deepEqual(history.read(narrow).points, points);
  assert.equal(history.read(narrow).points, history.read(wide).points);
  assert.equal(history.read(narrow).count, 43200);
  await history.sync([narrow, wide], 2);
  await history.sync([{ ...wide, limit: 1536 }], 2);
  await history.sync([wide], 2);
  assert.deepEqual(requests, ["1024", "1024", "1536"]);
});

test("module, metric keys, period and daily reset policy stay independent", async (t) => {
  const urls = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    urls.push(new URL(url));
    return response([{ ...points[0], numeric_value: urls.length }]);
  });
  const queries = [
    wide, { ...wide, moduleId: "other" }, { ...wide, hours: 168 }, { ...wide, keys: ["cpu", "mem"] },
    { ...wide, policy: "monthly" }, { ...wide, policy: "monthly-net" },
  ];
  const history = usePlotHistory();
  const sameSum = { ...wide, keys: ["mem", "cpu"] };
  await history.sync([...queries, sameSum], 1);
  assert.equal(urls.length, queries.length);
  assert.equal(new Set(queries.map(q => history.read(q).points[0].numeric_value)).size, queries.length);
  assert.equal(urls[3].searchParams.get("sum_key"), "mem");
  assert.equal(history.read(sameSum).points, history.read(queries[3]).points);
  assert.equal(urls[5].searchParams.get("counter_policy"), "monthly-net");
});

test("superseded, switched and cleared requests cannot publish late responses", async (t) => {
  const requests = [];
  t.mock.method(globalThis, "fetch", (url, { signal }) => new Promise(resolve => {
    // 模拟已进入响应阶段的请求，即使取消仍可能完成。
    requests.push({ url, signal, resolve });
  }));
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const history = usePlotHistory();
  const small = history.sync([narrow], 1);
  await tick();
  const large = history.sync([wide, narrow], 1);
  await tick();
  await history.sync([narrow], 1);
  assert.equal(requests.length, 2);
  assert.ok(requests[0].signal.aborted);
  assert.ok(history.read(narrow).loading);
  const revised = history.sync([narrow, wide], 2);
  await tick();
  assert.ok(requests[1].signal.aborted);
  requests[2].resolve(response());
  await revised;
  for (const old of requests.slice(0, 2)) old.resolve(response([]));
  await Promise.all([small, large]);
  assert.deepEqual(history.read(wide).points, points);
  const refresh = history.sync([wide], 3);
  await tick();
  const other = { ...wide, moduleId: "other" };
  const switched = history.sync([other], 3);
  await tick();
  assert.ok(requests[3].signal.aborted);
  history.clear();
  assert.ok(requests[4].signal.aborted);
  for (const task of requests.slice(3)) task.resolve(response([]));
  await Promise.all([refresh, switched]);
  assert.equal(history.read(wide), undefined);
  assert.equal(history.read(other), undefined);
});
