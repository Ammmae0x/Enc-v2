"use strict";
const fs = require("node:fs");
const path = require("node:path");

const MODULE_ORDER = [
  "js/ui.js",
  "js/charts.js",
  "js/store.js",
  "js/api.js",
  "js/views/overview.js",
  "js/views/queue_job.js",
  "js/views/queue_controls.js",
  "js/views/history_media.js",
  "js/views/studio_compare.js",
  "js/views/cockpit.js",
  "js/views/queue.js",
  "js/views/studio.js",
  "js/views/workflows.js",
  "js/views/history.js",
  "js/views/operations_analytics.js",
  "js/views/rss.js",
  "js/views/ops.js",
  "js/views/settings.js",
  "js/router.js",
  "app.js",
];

function stripModuleSyntax(src) {
  return src
    .replace(/^import\s+\{[^}]*\}\s+from\s+["'][^"']+["'];?\s*$/gm, "")
    .replace(/^export\s+\{[^}]*\};?\s*$/gm, "");
}

function unwrapFn(src, name) {
  const marker = `function ${name}() {`;
  const i = src.indexOf(marker);
  if (i < 0) return "";
  let depth = 0;
  let start = src.indexOf("{", i);
  for (let p = start; p < src.length; p++) {
    if (src[p] === "{") depth++;
    else if (src[p] === "}") {
      depth--;
      if (depth === 0) return src.slice(start + 1, p);
    }
  }
  return "";
}

function readDashboardSource(targetPath) {
  const resolved = path.resolve(targetPath || path.join(__dirname, "../bot/web/app.js"));
  const webDir = path.dirname(resolved);
  const jsDir = path.join(webDir, "js");
  if (path.basename(resolved) === "app.js" && fs.existsSync(jsDir)) {
    const read = (rel) => {
      const full = path.join(webDir, rel);
      return fs.existsSync(full) ? stripModuleSyntax(fs.readFileSync(full, "utf8")) : "";
    };
    const indent = (text) => text.split("\n").map((ln) => (ln.length ? " " + ln : ln)).join("\n");
    const byRel = Object.fromEntries(MODULE_ORDER.map((r) => [r, read(r)]));
    const slice = (src, startMarker, endMarker = null) => {
      const i = startMarker ? src.indexOf(startMarker) : 0;
      if (i < 0) return "";
      const j = endMarker ? src.indexOf(endMarker, i) : src.length;
      return src.slice(i, j < 0 ? src.length : j);
    };
    const ui = byRel["js/ui.js"];
    const charts = byRel["js/charts.js"];
    const store = byRel["js/store.js"];
    const api = byRel["js/api.js"];
    const overview = byRel["js/views/overview.js"];
    const queue = byRel["js/views/queue_job.js"] + "\n" + byRel["js/views/queue.js"];
    const studio = byRel["js/views/studio_compare.js"] + "\n" + byRel["js/views/studio.js"];
    const workflows = byRel["js/views/workflows.js"];
    const history = byRel["js/views/history_media.js"] + "\n" + byRel["js/views/history.js"];
    const rss = byRel["js/views/rss.js"];
    const ops = byRel["js/views/ops.js"];
    const settings = byRel["js/views/settings.js"];
    const router = byRel["js/router.js"];
    const initUiBody = unwrapFn(ui, "initUI");
    const keydownIdx = initUiBody.indexOf('document.addEventListener("keydown"');
    const keydownLine = keydownIdx >= 0 ? initUiBody.slice(keydownIdx, initUiBody.indexOf("});", keydownIdx) + 3) : "";
    const storePrefs = unwrapFn(store, "initStorePrefs");
    const routerInit = unwrapFn(router, "initRouter");
    const parts = [
      slice(ui, "const NS =", "const toast ="),
      charts,
      slice(ui, "const toast =", "async function openInspectModal("),
      keydownLine,
      slice(ui, "async function openInspectModal(", "function studio("),
      slice(store, "const VIEWS =", "const DASHBOARD_PRIVACY_SETTINGS ="),
      slice(storePrefs, "try {", "readDashboardPrivacy();"),
      slice(store, "const DASHBOARD_PRIVACY_SETTINGS =", "const LIVE ="),
      slice(store, "const TELEGRAM_THEME_PROPERTIES =", "function syncTelegramTheme("),
      "readDashboardPrivacy();",
      slice(api, "// HTTP Client", "function getApiKey("),
      slice(router, "const badges =", "// Polling & Lifecycle"),
      "(() => {\n" + unwrapFn(router, "initNav") + "\n})();",
      slice(ui, "function studio(", "function choices("),
      slice(history, "function parseExportedMediaList(", "async function exportHistoryCsv("),
      slice(studio, "async function compareFrames(", "const clearLiveTimer ="),
      slice(store, "const LIVE =", "function initStorePrefs("),
      slice(studio, "const clearLiveTimer ="),
      slice(queue, "function queuePresetOptions(", "async function configureJob("),
      slice(ui, "function choices(", "function field("),
      slice(queue, "async function configureJob(", "function queueViewport("),
      slice(settings, "async function sessions(", "function restoreCard("),
      slice(overview, "function nsfwScanLabel(", "function renderOverview("),
      slice(ui, "function field(", "function setMoreTrigger("),
      slice(settings, "function restoreCard(", "let latestSettingsData;"),
      slice(ops, "function webhookCard(", "function renderQuarantine("),
      slice(overview, "function renderOverview("),
      slice(queue, "function queueViewport("),
      workflows,
      rss,
      slice(history, "async function exportHistoryCsv("),
      byRel["js/views/operations_analytics.js"],
      slice(ops, "function renderQuarantine("),
      slice(settings, "let latestSettingsData;"),
      slice(router, "// Polling & Lifecycle", "function initNav("),
      routerInit,
      "syncNav();\nconnectSSE();\nrefresh();",
    ];
    return '"use strict";\n(() => {\n' + indent(parts.join("\n")) + "\n})();\n";
  }
  return fs.readFileSync(resolved, "utf8");
}

function serveJsAsset(route, p, webDir) {
  if (!p.startsWith("/js/")) return false;
  const rel = p.slice(1);
  if (rel.includes("..")) return false;
  const full = path.join(webDir, rel);
  if (fs.existsSync(full) && fs.statSync(full).isFile()) {
    route.fulfill({ contentType: "application/javascript", body: fs.readFileSync(full) });
    return true;
  }
  return false;
}

module.exports = { MODULE_ORDER, readDashboardSource, serveJsAsset };
