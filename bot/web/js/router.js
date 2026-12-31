import { queueUrl } from "./views/queue_controls.js";
import { mutate, req, reqSnapshot } from "./api.js";
import { clearProgressMotion } from "./charts.js";
import { LIVE, S, VIEWS, dashboardPrivacyProjection } from "./store.js";
import { $, btn, choices, diskDisplayMetrics, el, field, fmtBytes, fmtDur, icon, ramUsagePct, setMoreOpen, setMoreTrigger, studio, toast, tone } from "./ui.js";
import { renderHistory, stopHistoryStoryboards, stopHistoryThumbWork } from "./views/history.js";
import { analyticsCard, renderOps, renderQuarantine, webhookCard } from "./views/ops.js";
import { renderOverview } from "./views/overview.js";
import { applyQueueLayout, queueViewport, renderQueue, restoreQueueViewport } from "./views/queue.js";
import { renderRss } from "./views/rss.js";
import { renderSettings } from "./views/settings.js";
import { abortLiveFetch, clearLiveAgeTimer, clearLiveTimer, fetchLiveFrame, renderLive, shouldAutoRefreshLive, syncLiveAgeTimer, teardownLive, updateLive } from "./views/studio.js";
import { renderAutorules, renderPresets } from "./views/workflows.js";

const badges = {};
const updateChrome = (ov, offline = false) => {
 const setP = (p, t, lbl, cls) => { p.className = "status-pill " + cls; t.textContent = lbl; };
 if (offline) {
  setP($("sb-state-pill"), $("sb-state-text"), "Offline", "crit");
  setP($("mb-state-pill"), $("mb-state-text"), "Offline", "crit");
  $("sb-live").textContent = "Retrying…";
  return;
 }
 if (!ov) return;
 const lbl = ov.drain_state === "drained" ? "Drained" : ov.draining ? "Draining" : ov.paused ? "Paused" : "Running";
 const cls = ov.draining || ov.paused ? "warn" : "ok";
 setP($("sb-state-pill"), $("sb-state-text"), lbl, cls);
 setP($("mb-state-pill"), $("mb-state-text"), lbl, cls);
 $("sb-live").textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
 const ram = ramUsagePct(ov.memory);
 const ramLabel = ram == null ? "—" : ram.toFixed(0) + "%";
 const { pct: dsk, free: dFree } = diskDisplayMetrics(ov.disk);
 const dskLabel = dsk == null ? "—" : dsk.toFixed(0) + "%";
 $("mini-ram-txt").textContent = `${ramLabel} · ${fmtBytes(ov.memory?.used_bytes)}`;
 $("mini-ram-bar").hidden = ram == null;
 if (ram != null) {
  $("mini-ram-bar").value = ram;
  $("mini-ram-bar").className = "mini-bar " + tone(ram);
 }
 $("mini-disk-txt").textContent = `${dskLabel} · ${dFree == null ? "Free space unavailable" : fmtBytes(dFree) + " free"}`;
 $("mini-disk-bar").hidden = dsk == null;
 if (dsk != null) {
  $("mini-disk-bar").value = dsk;
  $("mini-disk-bar").className = "mini-bar " + tone(dsk);
 }
 const headroom = $("workspace-headroom");
 if (headroom) {
  const ramFree = ov.memory?.available_bytes ?? ov.memory?.free_bytes;
  headroom.hidden = false;
  const mediaFree = [dFree, ...(ov.disk?.volumes || []).map(volume => diskDisplayMetrics(volume).free)]
   .filter(value => value != null);
  const diskFree = mediaFree.length ? fmtBytes(Math.min(...mediaFree)) : "—";
  const floor = ov.disk_min_free_mb > 0 ? ` (${ov.disk_min_free_mb} MiB min)` : "";
  headroom.textContent = `Disk ${diskFree} free${floor} · RAM ${ramFree == null ? "—" : fmtBytes(ramFree)} available`;
 }
 $("sheet-meters").replaceChildren(el("span", "num", `RAM ${ramLabel}`), el("span", "num", `Disk ${dskLabel}`));
 for (const [id, n, c] of [["queue", ov.queue_length, ""], ["quarantine", ov.quarantine_count, ov.quarantine_count ? "warn" : ""], ["ops", ov.error_ring_count, ov.error_ring_count ? "crit" : ""]]) {
  if (badges[id]) { badges[id].hidden = !n; badges[id].textContent = String(n || 0); badges[id].className = "nav-badge " + c; }
 }
};
const syncNav = () => {
 const m = VIEWS.find((v) => v.id === S.view) || VIEWS[0];
 $("view-title").textContent = m.label;
 $("view-sub").textContent = m.sub;
 for (const n of document.querySelectorAll("[data-nav]")) n.setAttribute("aria-current", String(n.dataset.nav === S.view));
 const mb = document.querySelector('[data-nav="__more"]');
 if (mb) mb.setAttribute("aria-current", String(!m.p));
};
const go = (id) => {
 if (S.view !== id) {
  clearProgressMotion();
  S.viewScroll ??= new Map();
  // Do not replace a previously remembered position with the temporary
  // loading/error view when a slow navigation is abandoned.
  if (S.pendingViewScroll?.view !== S.view) S.viewScroll.set(S.view, window.scrollY);
  if (S.view === "live") teardownLive();
  if (S.view === "history") { stopHistoryThumbWork(); stopHistoryStoryboards(); }
  S.view = id;
  S.pendingViewScroll = { view: id, top: S.viewScroll.get(id) ?? 0 };
  // A new tab title must not leave the old tab's mutation controls clickable.
  const loading = el("section", "card empty-state",
   "Loading " + (VIEWS.find(v => v.id === id)?.label || id) + "…");
  loading.setAttribute("role", "status");
  $("view-actions").replaceChildren();
  $("view-root").replaceChildren(loading);
  window.scrollTo({ left: 0, top: 0, behavior: "instant" });
 }
 setMoreOpen(false);
 syncNav();
 refresh();
};
// Polling & Lifecycle
const RENDERERS = { overview: renderOverview, live: renderLive, queue: renderQueue, presets: renderPresets, autorules: renderAutorules, rss: renderRss, history: renderHistory, quarantine: renderQuarantine, ops: renderOps, settings: renderSettings };
const historyQueryParams = (includePage = true) => {
 const p = new URLSearchParams({ sort: S.hist.sort });
 if (includePage) p.set("page", String(S.hist.page));
 for (const k of ["q", "preset", "codec", "category"]) if (S.hist[k].trim()) p.set(k, S.hist[k].trim());
 return p;
};
const endpoint = () => {
 if (S.view === "queue") return queueUrl();
 if (S.view === "live") return "/api/overview";
 if (S.view !== "history") return "/api/" + S.view;
 return "/api/history?" + historyQueryParams(true).toString();
};
// SSE Real-Time Stream + Fallback Polling
function closeSSE() {
 clearTimeout(S.sseRetryTimer); S.sseRetryTimer = null;
 if (S.es) { S.es.close(); S.es = null; }
 S.sseLive = false;
 S.sseOverviewAt = null;
}
function updateStreamUptime(seconds) {
 if (seconds == null || !Number.isFinite(Number(seconds)) || Number(seconds) < 0) return;
 const value = fmtDur(Number(seconds));
 const overview = $("overview-uptime"), ops = $("ops-uptime");
 if (overview) overview.textContent = "Uptime " + value;
 if (ops) ops.textContent = value;
}
function acceptOverview(data) {
 const started = data?.sample_started;
 if (!Number.isFinite(started)) return true;
 if (S.overviewSampleStarted != null && started < S.overviewSampleStarted) return false;
 S.overviewSampleStarted = started;
 return true;
}
function connectSSE() {
 if (typeof EventSource === "undefined" || document.hidden || !S.pollMs || S.es) return;
 try {
  const es = new EventSource("/api/stream");
  S.es = es;
  es.addEventListener("open", () => {
   if (S.es !== es) return;
   S.sseLive = true;
   S.sseErrs = 0;
   S.sseBackoffMs = S.pollMs || 5000;
   if (S.view === "overview" || S.view === "live") schedulePoll(true);
  });
  es.addEventListener("overview", (ev) => {
   if (S.es !== es) return;
   try {
    const ov = dashboardPrivacyProjection("/api/overview", JSON.parse(ev.data));
    if (!acceptOverview(ov)) return;
    S.sseLive = true;
    if (S.view === "overview") { renderOverview(ov); restoreNavigationScroll(S.view); }
    else if (S.view === "live") { updateLive(ov); restoreNavigationScroll(S.view); }
    else updateChrome(ov);
    updateStreamUptime(ov.uptime_seconds);
    S.sseOverviewAt = performance.now();
    S.sseOverviewVersion += 1;
   } catch (_) { S.sseOverviewAt = null; }
  });
  es.addEventListener("heartbeat", (ev) => {
   // Only a stream that has already rendered a real snapshot can renew it.
   if (S.es !== es || S.sseOverviewAt == null) return;
   try {
    const data = JSON.parse(ev.data);
    if (!data || typeof data !== "object") return;
    S.sseOverviewAt = performance.now();
    const live = $("sb-live");
    if (live) live.textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    updateStreamUptime(data.uptime_seconds);
   } catch (_) {}
  });
  es.addEventListener("logs", (ev) => {
   if (S.es !== es) return;
   try {
    const msg = JSON.parse(ev.data);
    if (!Array.isArray(msg.entries)) return;
    const entries = msg.entries;
    S.sseLogsVersion = (S.sseLogsVersion || 0) + 1;
    if (msg.reset) S.liveLogs = entries.slice(-250);
    else if (entries.length) {
     // A fallback snapshot may already contain entries delivered by a
     // lagging stream. Sequences are monotonic until a stream reset.
     const last = S.liveLogs.at(-1)?.seq;
     S.liveLogs.push(...entries.filter(row => last == null || row.seq == null || row.seq > last));
     if (S.liveLogs.length > 250) S.liveLogs.splice(0, S.liveLogs.length - 250);
    }
    if (S.view === "ops" && typeof S.opsLogDraw === "function") S.opsLogDraw();
   } catch (_) {}
  });
  es.addEventListener("error", () => {
   if (S.es !== es) return;
   closeSSE();
   S.sseErrs += 1;
   if (S.sseErrs >= 2) reqSnapshot("/api/overview").catch(() => {});
   schedulePoll(true);
   if (!document.hidden && S.pollMs) {
    S.sseBackoffMs = Math.min(Math.max(S.sseBackoffMs * 2, 5000), 60000);
    S.sseRetryTimer = setTimeout(connectSSE, S.sseBackoffMs);
   }
  });
 } catch (_) {
  closeSSE();
 }
}
function hasFreshStreamOverview() {
 return S.sseLive && S.sseOverviewAt != null &&
  performance.now() - S.sseOverviewAt <= Math.max(6000, S.pollMs + 1000);
}
async function pollOpsLogs() {
 // An Ops page includes a backup file picker and a webhook form. A normal
 // refresh rebuilds those controls, so fallback polls only update the
 // existing log renderer (which preserves a paused viewport) and uptime.
 if (typeof S.opsLogDraw !== "function") return refresh();
 if (S.opsPollCtrl) return schedulePoll();
 const ctrl = new AbortController();
 S.opsPollCtrl = ctrl;
 const id = S.seq, logVersion = S.sseLogsVersion;
 const current = () => S.view === "ops" && S.seq === id && !ctrl.signal.aborted && !document.hidden && S.pollMs;
 try {
  const data = await reqSnapshot("/api/ops", ctrl.signal);
  if (!current() || S.sseLogsVersion !== logVersion || hasFreshStreamOverview()) return;
  if (Array.isArray(data?.logs)) {
   S.liveLogs = data.logs.slice(-250);
   S.opsLogDraw();
  }
  updateStreamUptime(data?.uptime_seconds);
 } catch (_) {
  // Keep the last available log tail and the user's inputs on transient errors.
 } finally {
  if (S.opsPollCtrl === ctrl) S.opsPollCtrl = null;
  if (current()) schedulePoll();
 }
}
function schedulePoll(skipSSE = false) {
 clearTimeout(S.timer); S.timer = null;
 if (!S.pollMs) { closeSSE(); return; }
 if (!skipSSE && !document.hidden && !S.es && !S.sseRetryTimer) connectSSE();
 if (document.hidden) return;
 if (S.view === "overview" || S.view === "live") {
  // An open stream can stall without an error. A cheap local watchdog avoids
  // duplicate network requests while snapshots arrive and polls when stale.
  S.timer = setTimeout(() => {
   if (hasFreshStreamOverview()) return schedulePoll();
   return refresh();
  }, S.backoffMs);
 } else if (S.view === "ops") {
  S.timer = setTimeout(() => {
   if (hasFreshStreamOverview()) return schedulePoll();
   return pollOpsLogs();
  }, S.backoffMs);
 } else if (S.view === "queue" && !S.qAddOpen) {
  S.timer = setTimeout(() => refresh(true), S.backoffMs);
 } else if (S.view === "rss" && S.rssRunning) {
  S.timer = setTimeout(refresh, S.backoffMs);
 }
}
function secondaryPanelPlaceholder(label) {
 const slot = el("div", "secondary-panel");
 slot.setAttribute("aria-live", "polite");
 slot.append(el("div", "card kpi-meta", "Loading " + label + "…"));
 return slot;
}
// Retain the last successful analytics card for its mounted panel only.
// Transient refresh failures must not erase readable data or its viewport.
const HISTORY_ANALYTICS_CARDS = new WeakMap();
async function loadSecondaryPanel(view, id, ctrl, deferredScroll = null) {
 const history = view === "history";
 const label = history ? "Preset efficiency" : "Webhooks";
 const path = history ? "/api/analytics" : "/api/webhooks";
 const slot = $("view-root").querySelector(".secondary-panel");
 const current = () => S.seq === id && S.view === view && !ctrl.signal.aborted &&
  $("view-root").querySelector(".secondary-panel") === slot;
 if (!slot || !current()) return;
 try {
  const data = await reqSnapshot(path, ctrl.signal);
  if (!current()) return;
  const stillAtInitialScroll = deferredScroll && Math.abs(window.scrollY - deferredScroll.actual) <= 0.5;
  if (history) {
   const signature = JSON.stringify(data);
   const previous = HISTORY_ANALYTICS_CARDS.get(slot);
   if (previous?.signature === signature && previous.card.parentNode === slot) {
    // No DOM churn or repeated announcements for an identical successful result.
    previous.status?.remove();
    previous.status = null;
   } else {
    const tableScroll = new Map(Array.from(slot.querySelectorAll("[data-analytics-table]"),
     table => [table.dataset.analyticsTable, table.scrollLeft]));
    const card = analyticsCard(data);
    slot.replaceChildren(card);
    HISTORY_ANALYTICS_CARDS.set(slot, { signature, card, status: null });
    for (const table of slot.querySelectorAll("[data-analytics-table]")) {
     if (tableScroll.has(table.dataset.analyticsTable)) table.scrollLeft = tableScroll.get(table.dataset.analyticsTable);
    }
   }
  } else slot.replaceChildren(webhookCard(data));
  // The primary view may have been shorter than the remembered viewport.
  // Complete restoration only when the reader has not scrolled elsewhere.
  if (stillAtInitialScroll) window.scrollTo({ left: 0, top: deferredScroll.top, behavior: "instant" });
 } catch (e) {
  if (!current() || e?.name === "AbortError" || e?.message === "Session expired") return;
  const previous = history ? HISTORY_ANALYTICS_CARDS.get(slot) : null;
  const retained = previous?.card.parentNode === slot;
  const error = el("section", "card");
  error.append(el("p", "kpi-meta", retained
   ? "Preset efficiency refresh failed. Showing the last successful results."
   : label + " unavailable. The rest of this view is still available."),
   btn("Retry", async () => {
    if (!current()) return;
    const retryCtrl = new AbortController();
    S.refreshCtrl = retryCtrl;
    const loading = el("div", "card kpi-meta", retained
     ? "Refreshing preset efficiency… Last successful results shown."
     : "Loading " + label.toLowerCase() + "…");
    if (retained) {
     previous.status?.remove();
     slot.append(loading); previous.status = loading;
    } else slot.replaceChildren(loading);
    try {
     await loadSecondaryPanel(view, id, retryCtrl);
    } finally {
     if (S.refreshCtrl === retryCtrl) S.refreshCtrl = null;
    }
   }, "btn sm"));
  if (retained) {
   previous.status?.remove();
   slot.append(error); previous.status = error;
  } else slot.replaceChildren(error);
 }
}
function restoreNavigationScroll(view) {
 const pending = S.pendingViewScroll;
 if (!pending || pending.view !== view || S.view !== view) return;
 S.pendingViewScroll = null;
 if (Math.abs(window.scrollY - pending.top) > 0.5) {
  window.scrollTo({ left: 0, top: pending.top, behavior: "instant" });
 }
 if (pending.top - window.scrollY > 0.5) return { top: pending.top, actual: window.scrollY };
}
function renderNavigationError(view) {
 if (S.pendingViewScroll?.view !== view || S.view !== view) return;
 const card = el("section", "card");
 card.setAttribute("role", "alert");
 card.append(el("p", "kpi-meta", "Could not load " + (VIEWS.find(v => v.id === view)?.label || view) + "."),
  btn("Retry", refresh, "btn sm primary"));
 $("view-root").replaceChildren(card);
}
async function refresh(conditionalQueue = false, afterMutation = false) {
 clearTimeout(S.timer); S.timer = null;
 if (S.opsPollCtrl) { S.opsPollCtrl.abort(); S.opsPollCtrl = null; }
 if (S.refreshCtrl) { try { S.refreshCtrl.abort(); } catch (_) {} }
 const ctrl = new AbortController();
 S.refreshCtrl = ctrl;
 const id = ++S.seq, view = S.view;
 let scheduled = false;
 if (view !== "ops") S.opsLogDraw = null;
 if (view !== "live" && LIVE.mounted) teardownLive();
 try {
  const primaryOverview = view === "overview" || view === "live";
  const streamVersion = S.sseOverviewVersion;
  const logStreamVersion = S.sseLogsVersion;
  // Queue and other views still refresh their own data. Skip the redundant
  // chrome-only overview request when a recent streaming snapshot exists.
  const freshStream = !afterMutation && hasFreshStreamOverview();
  // Only quiet background queue polls may skip the renderer. Navigation,
  // mutation and explicit refresh always retrieve a complete queue view.
  const queueToken = view === "queue" && conditionalQueue === true && !S.pendingViewScroll
   ? S.queueSnapshotToken : null;
  const path = endpoint();
  const primaryRequest = reqSnapshot(queueToken ? path + (path.includes("?") ? "&since=" : "?since=") + encodeURIComponent(queueToken) : path, ctrl.signal);
  const chromeRequest = primaryOverview || freshStream ? Promise.resolve() :
   reqSnapshot("/api/overview", ctrl.signal).then(ov => {
    if (ov && S.seq === id && !ctrl.signal.aborted
      && (Number.isFinite(ov.sample_started) || S.sseOverviewVersion === streamVersion) && acceptOverview(ov)) updateChrome(ov);
   }).catch(() => {});
  const data = await primaryRequest;
  if (S.seq !== id || ctrl.signal.aborted) return;
  const queueUnchanged = view === "queue" && data?.unchanged === true;
  if (queueUnchanged && (!queueToken || data.snapshot_token !== queueToken)) {
   S.queueSnapshotToken = null;
   throw new Error("Queue snapshot changed — retrying");
  }
  if (view === "queue" && !queueUnchanged) S.queueSnapshotToken = data?.snapshot_token || null;
  const secondary = view === "history" || view === "ops";
  if (secondary) data.secondaryPending = true;
  const newerStream = S.sseOverviewVersion !== streamVersion;
  let deferredScroll = null;
  const overviewCurrent = !primaryOverview
   || (Number.isFinite(data?.sample_started) ? acceptOverview(data) : !newerStream);
  if (!queueUnchanged && overviewCurrent) {
   // Ops can receive new log entries while its full snapshot is in flight.
   // Keep the current streamed ring instead of erasing those entries with
   // an older REST response (which the live stream would not replay).
   const renderData = view === "ops" && S.sseLogsVersion !== logStreamVersion
    ? { ...data, logs: S.liveLogs } : data;
   (RENDERERS[view] || renderOverview)(renderData);
   deferredScroll = restoreNavigationScroll(view);
   if (view === "queue" && S.qJump) {
    const id = S.qJump;
    S.qJump = "";
    const row = [...document.querySelectorAll("[data-queue-job]")].find(node => node.dataset.queueJob === id);
    if (row) {
     row.tabIndex = -1;
     row.scrollIntoView({block: "center"});
     row.focus({preventScroll: true});
    } else toast("That job is no longer in the queue", "info");
   }
  }
  S.backoffMs = S.pollMs || 5000;
  // Keep the foreground poll cadence even if a secondary request is slow.
  schedulePoll(); scheduled = true;
  // History and log controls remain usable while independent analytics or
  // webhook data loads. Fill only the auxiliary slot, never rebuild the table.
  await Promise.all([chromeRequest, secondary ? loadSecondaryPanel(view, id, ctrl, deferredScroll) : Promise.resolve()]);
  if (S.seq !== id || ctrl.signal.aborted) return;
 } catch (e) {
  if (S.seq !== id || ctrl.signal.aborted || (e && e.name === "AbortError")) return;
  ctrl.abort();
  if (e.message !== "Session expired") {
   updateChrome(null, true);
   toast(e.message || "Network error", "err");
   renderNavigationError(view);
  }
  S.backoffMs = Math.min(Math.max(S.backoffMs * 2, 5000), 60000);
 } finally {
  if (S.refreshCtrl === ctrl) S.refreshCtrl = null;
 }
 if (!scheduled) schedulePoll();
}
function initQuickNav() {
 const trigger = $("quick-nav-toggle"), dialog = $("quick-nav-dialog"), input = $("quick-nav-search");
 const results = $("quick-nav-results"), count = $("quick-nav-count"), close = $("quick-nav-close");
 if (!trigger || !dialog || !input || !results || !count || !close) return;
 let buttons = [], previousFocus = null, queryTimer = null, searchRequest = null;
 const stopSearch = () => {
  clearTimeout(queryTimer);
  searchRequest?.abort();
  queryTimer = null;
  searchRequest = null;
 };
 const available = async () => reqSnapshot("/api/overview");
 const actions = [
  { label: "Toggle Drain", text: "Arm or release maintenance drain", run: async () => {
   const state = await available();
   const enabled = !state.draining && state.drain_state !== "drained";
   await mutate("/api/ops/drain", {enabled}, enabled ? "Drain enabled" : "Drain released");
  }},
  { label: "Pause/Resume Queue", text: "Toggle the queue’s manual pause", run: async () => {
   const state = await available();
   await mutate(state.paused ? "/api/queue/resume" : "/api/queue/pause", {},
    state.paused ? "Queue resumed" : "Queue paused");
  }},
  { label: "Apply Workflow Profile", text: "Choose a saved workflow", run: async () => {
   const settings = await reqSnapshot("/api/settings");
   const names = Object.keys(settings.workflow_profiles || {});
   if (!names.length) return toast("No saved workflow profiles", "info");
   const picker = studio("Apply Workflow Profile");
   const select = choices(names.map(name => [name, name]), names[0]);
   picker.append(field("Workflow profile", select), btn("Apply", async () => {
    await mutate("/api/settings/profile", {profile: select.value}, "Workflow profile applied");
    S.pending = {};
    picker.close();
   }, "btn primary"));
   select.focus();
  }},
  { label: "Refresh", text: "Update the current view", run: () => refresh(false, true) },
 ];

 const match = (term, entry) => {
  const label = entry.label.toLowerCase();
  const searchable = [entry.id, label, entry.mb, entry.text].filter(Boolean).join(" ").toLowerCase();
  if (searchable.includes(term)) return true;
  if (term.length < 2) return false;
  let next = 0;
  for (const char of label) {
   if (char === term[next]) next += 1;
   if (next === term.length) return true;
  }
  return false;
 };
 const jump = id => {
  S.qPage = 1;
  S.qSearch = "";
  S.qStage = "all";
  S.qHost = S.qPreset = S.qPriority = S.qAnchor = "";
  S.qJump = id;
  go("queue");
 };
 const render = (jobs = []) => {
  const terms = input.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const entries = [
   ...VIEWS.map(view => ({...view, text: view.sub, current: view.id === S.view,
    run: () => { if (view.id !== S.view) go(view.id); }})),
   ...actions,
  ].filter(entry => terms.every(term => match(term, entry)));
  entries.push(...jobs.map(job => ({
   label: job.name, id: "queue", text: `Queue position ${job.position}`,
   run: () => jump(job.id),
  })));
  buttons = entries.map(entry => {
   const button = el("button", "quick-nav-result");
   button.type = "button";
   button.append(icon(entry.id || "settings"));
   const text = el("span", "quick-nav-result-text");
   text.append(el("strong", "", entry.label), el("span", "kpi-meta", entry.text));
   button.append(text);
   if (entry.current) button.setAttribute("aria-current", "page");
   button.addEventListener("click", async () => {
    dialog.close();
    try { await entry.run(); } catch (error) { toast(error.message || "Command unavailable", "err"); }
   });
   return button;
  });
  results.replaceChildren(...buttons);
  count.textContent = entries.length ? `${entries.length} result${entries.length === 1 ? "" : "s"}` : "No matches";
 };
 const search = () => {
  stopSearch();
  render();
  const query = input.value.trim().replace(/^job\s+/i, "").slice(0, 128);
  if (query.length < 3) return;
  queryTimer = setTimeout(async () => {
   const request = new AbortController();
   searchRequest = request;
   try {
    const data = await reqSnapshot("/api/queue?page_size=12&q=" + encodeURIComponent(query), request.signal);
    if (dialog.open && searchRequest === request && document.activeElement === input) render(data.items || []);
   } catch (_) {
    // The command list stays usable if a queue search expires.
   } finally {
    if (searchRequest === request) searchRequest = null;
   }
  }, 250);
 };
 const nestedModal = () => document.querySelector("dialog[open]") ||
  ["confirm-modal", "inspect-modal", "more-sheet"].some(id => !$(id)?.hidden);
 const open = () => {
  if (dialog.open) { input.focus(); return; }
  if (nestedModal()) return;
  previousFocus = document.activeElement === document.body ? trigger : document.activeElement;
  input.value = "";
  render();
  dialog.showModal();
  trigger.setAttribute("aria-expanded", "true");
  input.focus();
 };
 trigger.addEventListener("click", open);
 close.addEventListener("click", () => dialog.close());
 dialog.addEventListener("keydown", e => {
  if (e.isComposing) return;
  if (e.key === "Escape") {
   e.preventDefault();
   dialog.close();
  } else if (e.key === "Tab") {
   const last = buttons.at(-1) || input;
   if (e.shiftKey && document.activeElement === close) {
    e.preventDefault();
    last.focus();
   } else if (!e.shiftKey && document.activeElement === last) {
    e.preventDefault();
    close.focus();
   }
  }
 });
 dialog.addEventListener("close", () => {
  stopSearch();
  trigger.setAttribute("aria-expanded", "false");
  const focusTarget = previousFocus?.isConnected && typeof previousFocus.focus === "function" ? previousFocus : trigger;
  focusTarget.focus({preventScroll:true});
  previousFocus = null;
 });
 input.addEventListener("input", search);
 input.addEventListener("keydown", e => {
  if (e.isComposing || !buttons.length) return;
  if (e.key === "Enter") { e.preventDefault(); buttons[0].click(); }
  else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
   e.preventDefault(); buttons[e.key === "ArrowDown" ? 0 : buttons.length - 1].focus();
  }
 });
 results.addEventListener("keydown", e => {
  const index = buttons.indexOf(document.activeElement);
  if (index < 0 || e.isComposing) return;
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
   e.preventDefault();
   const next = index + (e.key === "ArrowDown" ? 1 : -1);
   if (next < 0) input.focus();
   else buttons[Math.min(next, buttons.length - 1)].focus();
  }
 });
 document.addEventListener("keydown", e => {
  if (e.defaultPrevented || e.repeat || e.isComposing || e.altKey || e.shiftKey || !(e.ctrlKey || e.metaKey) || e.key.toLowerCase() !== "k") return;
  const target = e.target;
  if (!dialog.open && (target?.isContentEditable || target?.matches?.("input,textarea,select") || nestedModal())) return;
  e.preventDefault(); open();
 });
}

function initNav() {
 const navGroups = {overview: "Monitor", presets: "Automation", history: "Insights", quarantine: "System"};
 for (const v of VIEWS) {
  if (navGroups[v.id]) {
   const group = el("div", "nav-group-title", navGroups[v.id]);
   group.setAttribute("aria-hidden", "true");
   $("sidebar-nav").append(group);
  }
  const it = el("button", "nav-item");
  it.type = "button"; it.dataset.nav = v.id;
  const b = el("span", "nav-badge"); b.hidden = true; badges[v.id] = b;
  it.append(icon(v.id), el("span", "", v.label), b);
  it.addEventListener("click", () => go(v.id));
  $("sidebar-nav").append(it);
  if (v.p) {
   const mb = el("button", "bnav-btn");
   mb.type = "button"; mb.dataset.nav = v.id;
   mb.setAttribute("aria-label", v.label);
   mb.append(icon(v.id), el("span", "", v.mb || v.label));
   mb.addEventListener("click", () => go(v.id));
   $("bottom-nav").append(mb);
  } else {
   const sb = el("button", "nav-item");
   sb.type = "button"; sb.dataset.nav = v.id;
   sb.append(icon(v.id), el("span", "", v.label));
   sb.addEventListener("click", () => go(v.id));
   $("more-nav").append(sb);
  }
 }
 const more = el("button", "bnav-btn");
 more.type = "button"; more.dataset.nav = "__more";
 more.setAttribute("aria-haspopup", "dialog");
 more.setAttribute("aria-controls", "more-sheet");
 more.setAttribute("aria-expanded", "false");
 setMoreTrigger(more);
 more.append(icon("more"), el("span", "", "More"));
 more.addEventListener("click", () => setMoreOpen($("more-sheet").hidden));
 $("bottom-nav").append(more);
 $("more-close").addEventListener("click", () => setMoreOpen(false));
 $("more-sheet").addEventListener("click", (e) => { if (e.target === $("more-sheet")) setMoreOpen(false); });
 window.matchMedia?.("(max-width: 899px)").addEventListener?.("change", e => {
  if (!e.matches) setMoreOpen(false);
 });
 const logout = () => { closeSSE(); return req("/logout", {}).then(() => location.replace("/login")).catch((e) => toast(e.message, "err")); };
 $("logout-btn").addEventListener("click", logout);
 $("mb-logout-btn").addEventListener("click", logout);
}

function initRouter() {
window.matchMedia?.("(max-width: 680px)").addEventListener?.("change", () => {
 if (S.view !== "queue" || S.qLayout !== "auto") return;
 const host = $("view-root").querySelector(":scope > .queue-table-host");
 const table = host?.querySelector(".queue-table"), viewport = queueViewport(table);
 applyQueueLayout(table);
 if (host) restoreQueueViewport(host, viewport);
});
document.addEventListener("visibilitychange", () => {
 clearTimeout(S.timer); S.timer = null;
 if (document.hidden) { clearProgressMotion(); closeSSE(); clearLiveTimer(); clearLiveAgeTimer(); abortLiveFetch(); return; }
 connectSSE();
 if (S.view === "overview" || S.view === "live" || S.view === "queue" || S.view === "ops" || S.view === "rss") refresh();
 // Restore an interrupted initial frame even when the encoder is paused
 // or periodic preview refresh is off. Do not restart an existing still.
 if (S.view === "live" && LIVE.mounted && LIVE.active) {
  syncLiveAgeTimer();
  const manual = LIVE.pendingManual;
  if (manual || shouldAutoRefreshLive() || !LIVE.hasFrame) {
   // Consume a queued manual request here rather than sending an automatic
   // extraction followed immediately by the same user's refresh.
   LIVE.pendingManual = false;
   fetchLiveFrame(manual);
  }
 }
});
}

export { badges, updateChrome, syncNav, go, RENDERERS, historyQueryParams, endpoint, closeSSE, updateStreamUptime, connectSSE, hasFreshStreamOverview, pollOpsLogs, schedulePoll, secondaryPanelPlaceholder, HISTORY_ANALYTICS_CARDS, loadSecondaryPanel, restoreNavigationScroll, renderNavigationError, refresh, initQuickNav, initNav, initRouter };
