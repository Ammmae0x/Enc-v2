"use strict";
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");

const readWeb = (name) => readFileSync(join(__dirname, "../bot/web", name), "utf8");
const appSrc = require("./dashboard_source.cjs").readDashboardSource();
const loginSrc = readWeb("login.js");

function section(src, start, end) {
  const i = src.indexOf(start);
  const j = src.indexOf(end, i);
  assert(i >= 0 && j > i, `section not found: ${start} .. ${end}`);
  return src.slice(i, j);
}

const noop = () => {};
function makeEl(tag, cls = "", textContent = "") {
  const events = {};
  const attrs = {};
  const node = {
    tag,
    cls,
    textContent,
    style: {},
    dataset: {},
    attrs,
    children: [],
    hidden: false,
    disabled: false,
    value: "",
    complete: true,
    naturalWidth: 640,
    naturalHeight: 360,
    classList: { add: noop, remove: noop, toggle: noop },
    append(...xs) { this.children.push(...xs); },
    replaceWith: noop,
    replaceChildren: noop,
    setAttribute(k, v) { attrs[k] = String(v); },
    getBoundingClientRect() { return { left: 0, width: 200 }; },
    focus: noop,
    click: noop,
    remove: noop,
    addEventListener(name, cb) { events[name] = cb; },
    fire(name, ev = {}) { if (events[name]) events[name](ev); },
  };
  return node;
}

function runFmtAndSvg() {
  const env = vm.createContext({
    NS: "http://www.w3.org/2000/svg",
    document: { createElementNS: (_ns, tag) => makeEl(tag), createElement: (tag) => makeEl(tag) },
    el: (tag, cls, txt) => makeEl(tag, cls, txt),
  });
  const fns = vm.runInContext(
    section(appSrc, "const svg = ", "const btn = ") +
      section(appSrc, "const fmtTime = ", "const fmtNum = ") +
      section(appSrc, "const tone = ", "// Toast") +
      "\n;({fmtTime, svgGauge, svgSpark, svgBar, svgDailyChart});",
    env
  );
  const expected = fns.fmtTime(1700000000);
  assert.notEqual(expected, "—");
  assert.equal(fns.fmtTime("1700000000"), expected);
  assert.equal(fns.fmtTime(" 1700000000.5 "), expected);
  assert.equal(fns.fmtTime("not-a-date"), "—");

  const gauge = fns.svgGauge(NaN);
  assert.equal(gauge.attrs["aria-label"], "0.0%");
  const gaugeInf = fns.svgGauge(Infinity);
  assert.equal(gaugeInf.attrs["aria-label"], "0.0%");
  const bar = fns.svgBar("bad", false);
  assert.equal(bar.attrs["aria-valuenow"], "0");
  const spark = fns.svgSpark([10, NaN, Infinity, 50], NaN);
  assert(!spark.children.some((c) => String(c.attrs.points || "").includes("NaN")));
  const daily = fns.svgDailyChart([{ day: "2026-01-01", saved_gb: NaN }, { day: "2026-01-02", saved_gb: Infinity }]);
  const serialized = JSON.stringify(daily);
  assert(!serialized.includes("NaN") && !serialized.includes("Infinity"));
}

async function runExportHistoryCsv() {
  const seenUrls = [];
  const toasts = [];
  let histFilter = { q: "initial", sort: "newest", preset: "", codec: "", category: "", page: 1 };
  const env = vm.createContext({
    location: { replace: noop },
    URL: { createObjectURL: () => "blob:csv", revokeObjectURL: noop },
    URLSearchParams,
    document: { createElement: () => makeEl("a"), body: { append: noop } },
    setTimeout: noop,
    toast: (msg) => toasts.push(msg),
    historyQueryParams: (inc) => {
      const p = new URLSearchParams({ sort: histFilter.sort });
      if (inc) p.set("page", String(histFilter.page));
      if (histFilter.q) p.set("q", histFilter.q);
      return p;
    },
    fetch: async (url) => {
      seenUrls.push(url);
      return {
        ok: true,
        status: 200,
        headers: { get: (k) => (k === "X-Export-Count" ? "  42  " : null) },
        blob: async () => ({}),
      };
    },
  });
  vm.runInContext(section(appSrc, "async function exportHistoryCsv", "function renderHistory"), env);
  const frozenQs = env.historyQueryParams(false).toString();
  histFilter.q = "mutated_later";
  await env.exportHistoryCsv(7, frozenQs);
  assert.equal(seenUrls[0], "/api/history/export?sort=newest&q=initial");
  assert.equal(toasts[0], "Exported 42 row(s) to CSV");
}

async function runRefreshAndSse() {
  const requested = [];
  const resolvers = {};
  const rendered = [];
  const esHandlers = {};
  const S = {
    view: "history",
    seq: 0,
    timer: null,
    pollMs: 5000,
    backoffMs: 5000,
    sseBackoffMs: 5000,
    refreshCtrl: null,
    es: null,
    sseLive: false,
    sseRetryTimer: null,
    sseErrs: 0,
    liveLogs: [],
    qAddOpen: false,
    rssRunning: false,
  };
  const env = vm.createContext({
    S,
    LIVE: { mounted: false },
    document: { hidden: false },
    window: {},
    AbortController,
    clearTimeout: noop,
    setTimeout: () => 123,
    EventSource: class {
      addEventListener(name, cb) { esHandlers[name] = cb; }
      close() {}
    },
    endpoint: () => `/api/${S.view}`,
    req: (url, _body, signal) => {
      requested.push({ url, signal });
      return new Promise((resolve, reject) => {
        if (signal) signal.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
        resolvers[url] = resolve;
      });
    },
    updateChrome: noop,
    teardownLive: noop,
    toast: noop,
    RENDERERS: {
      history: (d) => rendered.push(["history", d]),
      queue: (d) => rendered.push(["queue", d]),
    },
    renderOverview: (d) => rendered.push(["overview", d]),
  });
  env.reqSnapshot = (path, signal) => env.req(path, undefined, signal);
  // The router now also defines a keyboard listener inside initQuickNav.
  // End at the actual top-level visibility listener rather than cutting a
  // nested function body in half. All lifecycle assertions remain unchanged.
  vm.runInContext(section(appSrc, "function closeSSE", 'document.addEventListener("visibilitychange"'), env);

  // SSE error must back off sseBackoffMs without touching HTTP backoffMs
  env.connectSSE();
  esHandlers.error();
  assert.equal(S.backoffMs, 5000);
  assert.equal(S.sseBackoffMs, 10000);
  env.connectSSE();
  esHandlers.open();
  assert.equal(S.sseBackoffMs, 5000);

  // Start slow history refresh, then switch to queue before history completes
  const pHist = env.refresh();
  const firstSignal = requested[0].signal;
  S.view = "queue";
  const pQueue = env.refresh();
  assert.equal(firstSignal.aborted, true);

  resolvers["/api/history"]({ items: [] });
  await pHist;
  // Must NOT issue secondary /api/analytics after S.seq changed!
  assert.equal(requested.some((r) => r.url === "/api/analytics"), false);

  resolvers["/api/queue"]({ items: [1] });
  resolvers["/api/overview"]({ ok: true });
  await pQueue;
  assert.deepEqual(rendered, [["queue", { items: [1] }]]);
}

async function runCompareFramesGuards() {
  const els = [];
  const dialog = makeEl("dialog");
  const env = vm.createContext({
    AbortController, setTimeout, clearTimeout,
    el: (tag, cls, txt) => { const n = makeEl(tag, cls, txt); els.push(n); return n; },
    svg: (tag) => makeEl(tag),
    studio: () => dialog,
    btn: (lbl, fn) => { const n = makeEl("button", "btn", lbl); n.fn = fn; return n; },
    req: async () => ({ before: "data:a", after: "data:b" }),
  });
  vm.runInContext(section(appSrc, "async function compareFrames", "const LIVE ="), env);
  await env.compareFrames();
  const stage = els.find((n) => n.cls === "split-view");
  const range = els.find((n) => n.cls === "split-range");
  // Multi-touch slider drag: pointer 1 grabs, pointer 2 move must be ignored
  stage.fire("pointerdown", { pointerId: 1, pointerType: "touch", clientX: 40 });
  assert.equal(range.value, "20");
  stage.fire("pointermove", { pointerId: 2, pointerType: "touch", clientX: 180 });
  assert.equal(range.value, "20");
  // lostpointercapture on stage in slider mode releases drag
  stage.fire("lostpointercapture", { pointerId: 1, pointerType: "touch" });
  stage.fire("pointermove", { pointerId: 1, pointerType: "touch", clientX: 160 });
  assert.equal(range.value, "20");
}

async function runLoginUnlockOnFailure() {
  const ids = {};
  const $ = (id) => (ids[id] ??= makeEl(id));
  const scheduled = [];
  const env = vm.createContext({
    document: { getElementById: $ },
    location: { search: "" },
    AbortController,
    URLSearchParams,
    clearTimeout: noop,
    setTimeout: (fn, ms) => { scheduled.push(ms); return scheduled.length; },
    fetch: async () => ({ ok: false, status: 429, json: async () => ({ error: "Too many requests" }) }),
  });
  vm.runInContext(loginSrc, env);
  $("send").disabled = false;
  await $("send").onclick();
  assert.equal($("send").disabled, false);
  assert.equal($("send").textContent, "Send Code to Telegram");
  assert.equal($("login-error").textContent, "Please wait before trying again.");
  assert.equal(scheduled.includes(30000), false);
}

(async () => {
  runFmtAndSvg();
  await runExportHistoryCsv();
  await runRefreshAndSse();
  await runCompareFramesGuards();
  await runLoginUnlockOnFailure();
  console.log("audit_phase4_dashboard: PASS");
})();
