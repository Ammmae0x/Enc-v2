import { req, reqSnapshot } from "../api.js";
import { svgDailyChart } from "../charts.js";
import { historyQueryParams, refresh, secondaryPanelPlaceholder } from "../router.js";
import { DASHBOARD_PRIVACY, S } from "../store.js";
import { $, btn, el, fmtBytes, fmtDur, fmtNum, fmtTime, kpiCard, makeTable, studio, toast } from "../ui.js";
import { analyticsCard } from "./ops.js";
import { parseExportedMediaList, previewExportedMediaList, downloadLink, HISTORY_THUMB_TILES, HISTORY_THUMB_TILE_LIMIT, WATCH_POSITIONS, WATCH_POSITION_LIMIT, HISTORY_THUMB_PENDING, HISTORY_THUMB_ENTRIES, historyThumbObserver, activeHistoryThumb, historyWatchCount, pumpHistoryThumbs, releaseHistoryThumb, observeHistoryThumb, disposeHistoryThumb, interruptHistoryThumb, stopHistoryThumbWork, pruneHistoryThumbTiles, historyThumb, watch } from "./history_media.js";

async function exportHistoryCsv(fallbackCount = 0, frozenQs = null) {
 const qs = frozenQs != null ? frozenQs : historyQueryParams(false).toString();
 const res = await fetch("/api/history/export?" + qs, {
  credentials: "same-origin",
 });
 if (res.status === 401) { location.replace("/login"); return; }
 if (!res.ok) throw new Error(`CSV export failed (${res.status})`);
 const m = (res.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/);
 const fname = m ? m[1] : `enc-v2-history-${new Date().toISOString().slice(0, 10)}.csv`;
 const url = URL.createObjectURL(await res.blob()), a = document.createElement("a");
 a.href = url; a.download = fname; document.body.append(a); a.click(); a.remove();
 setTimeout(() => URL.revokeObjectURL(url), 1000);
 const rawHeader = res.headers.get("X-Export-Count");
 const rawCount = rawHeader != null ? rawHeader.trim() : "";
 const parsedCount = rawCount !== "" ? Number(rawCount) : NaN;
 const count = Number.isFinite(parsedCount) && parsedCount >= 0 ? parsedCount : fallbackCount;
 toast(`Exported ${count} row(s) to CSV`, "ok");
}
const HISTORY_TABLE_SIGNATURES = new WeakMap();
const HISTORY_STORYBOARDS = new WeakMap();
function stopHistoryStoryboards(table = $("view-root").querySelector(".history-table")) {
 const controllers = table && HISTORY_STORYBOARDS.get(table);
 if (!controllers) return;
 for (const controller of controllers.values()) controller.dispose();
 HISTORY_STORYBOARDS.delete(table);
}
const HISTORY_PAGER_STATE = new WeakMap();
const HISTORY_EXPORT_STATE = new WeakMap();
import { operationsAnalyticsCard } from "./operations_analytics.js";


const HISTORY_AUTOSUB_TAGS = new Map([
 ["matching_track_present", ["ok", "EN subtitle tag present"]],
 ["tag_absent", ["warn", "expected EN tag absent"]],
 ["tag_mismatch", ["warn", "EN tag mismatch"]],
 ["ambiguous", ["warn", "EN tags ambiguous"]],
]);
const HISTORY_AUTOSUB_STATUSES = new Map([
 ["not_eligible", "not eligible"], ["no_audio", "no audio"],
 ["audio_unverified", "audio inventory unverified"],
 ["skipped_stream_copy", "skipped (stream copy)"],
 ["not_generated", "no generated SRT"], ["command_unchanged", "command unchanged"],
 ["error", "attempt error"],
]);

function historyAutosubBadge(receipt) {
 if (!receipt || typeof receipt !== "object") return null;
 const origin = ["global", "job", "default"].includes(receipt.origin) ? " (" + receipt.origin + ")" : "";
 const mode = receipt.mode;
 if (mode === "off" && receipt.status === "off") return ["info", "Auto-Sub off" + origin];
 if (mode !== "soft" && mode !== "hard") return ["warn", "Auto-Sub evidence unverified"];
 const prefix = mode === "soft" ? "SoftSub: " : "HardSub: ";
 if (receipt.status === "planned") {
  if (mode === "hard") return ["info", "HardSub planned (output unverified)"];
  const [tone, label] = HISTORY_AUTOSUB_TAGS.get(receipt.output_tag_status) || ["warn", "output tag unverified"];
  return [tone, prefix + label];
 }
 return ["warn", prefix + (HISTORY_AUTOSUB_STATUSES.get(receipt.status) || "evidence unverified")];
}


function historyQualityWarning(row) {
 const threshold = row?.quality_warning_threshold;
 const score = row?.ssim, worst = row?.quality_worst_ssim;
 const count = row?.quality_low_window_count, total = row?.quality_sample_windows;
 const validThreshold = typeof threshold === "number" && Number.isFinite(threshold) && threshold >= 0 && threshold <= 1;
 const meanBounded = typeof score === "number" && Number.isFinite(score) && score >= -1 && score <= 1 && validThreshold;
 const local = row?.quality_local_below_threshold === true && validThreshold && typeof worst === "number"
  && Number.isFinite(worst) && worst >= 0 && worst < threshold && Number.isInteger(count) && Number.isInteger(total)
  && count >= 1 && count <= total && total <= 3;
 const meanWarn = row?.quality_below_threshold === true && (!meanBounded || score < threshold);
 if (meanWarn) return (meanBounded ? `Low SSIM · ${score} < ${threshold}` : "Low SSIM") + (local ? ` · worst ${worst}` : "");
 return local ? `Local SSIM · ${worst} < ${threshold} (${count}/${total} windows)` : null;
}

function renderHistory(d) {
 const root = $("view-root"), previousSearch = root.querySelector(".history-search");
 const searchFocused = previousSearch && document.activeElement === previousSearch;
 const selection = searchFocused ? [previousSearch.selectionStart, previousSearch.selectionEnd, previousSearch.selectionDirection] : null;
 S.hist.page = d.page;
 const sum = d.summary || {}, fac = d.facets || {}, items = d.items || [], life = d.lifetime || {};
 const thumbKeys = pruneHistoryThumbTiles(items);
 const totalCount = d.total ?? items.length;
 const frozenQs = historyQueryParams(false).toString();
 const viewportKey = JSON.stringify([frozenQs, d.page]);
 const oldTable = root.querySelector(".history-table");
 let viewport = null;
 if (oldTable?.dataset.historyViewport === viewportKey) {
  const stickyBottom = Math.max(0, document.querySelector(".mobile-bar")?.getBoundingClientRect().bottom || 0);
  const rect = oldTable.getBoundingClientRect();
  const anchor = rect.top <= stickyBottom && rect.bottom > stickyBottom
   ? Array.from(oldTable.querySelectorAll("tbody tr")).find(row => row.getBoundingClientRect().bottom > stickyBottom)
   : null;
  viewport = {left:oldTable.scrollLeft, anchor:anchor?.dataset.historyRow
   ? {id:anchor.dataset.historyRow, top:anchor.getBoundingClientRect().top} : null};
 }
 const viewActions = $("view-actions");
 let expBtn = viewActions.querySelector(".history-export");
 let exportState = expBtn && HISTORY_EXPORT_STATE.get(expBtn);
 if (!exportState) {
  exportState = {count:totalCount, query:frozenQs};
  const snapshot = exportState;
  expBtn = btn("Export CSV", () => exportHistoryCsv(snapshot.count, snapshot.query),
   "btn sm history-export", () => !snapshot.count);
  HISTORY_EXPORT_STATE.set(expBtn, exportState);
 }
 // A click captures this rendered query/count. Polls update only the next
 // click's snapshot and must not enable another export while one is pending.
 Object.assign(exportState, {count:totalCount, query:frozenQs});
 expBtn.disabled = !totalCount || expBtn.dataset.queueBusy === "true";
 let refreshHistory = viewActions.querySelector(".history-refresh");
 if (!refreshHistory) refreshHistory = btn("Refresh History", () => refresh(), "btn sm history-refresh");
 const wrapped = d.wrapped_report_enabled === true
  ? viewActions.querySelector(".history-wrapped") || btn("Wrapped", () => openWrappedModal(), "btn sm history-wrapped")
  : null;
 if (refreshHistory.parentNode === viewActions) {
  // Keep both native controls mounted, including an in-flight export.
  for (const child of Array.from(viewActions.children)) if (child !== expBtn && child !== refreshHistory && child !== wrapped) child.remove();
  if (viewActions.children[0] !== expBtn) viewActions.insertBefore(expBtn, refreshHistory);
  if (wrapped && wrapped.parentNode !== viewActions) viewActions.append(wrapped);
 } else {
  viewActions.replaceChildren(expBtn, refreshHistory, ...(wrapped ? [wrapped] : []));
 }
 const count = sum.total_jobs ?? totalCount;
 const measured = Number.isInteger(sum.measured_size_jobs) ? sum.measured_size_jobs : null;
 const net = measured != null ? sum.measured_saved_bytes : sum.total_saved_bytes;
 const netInput = measured != null ? sum.measured_input_bytes : sum.total_input_bytes;
 const pct = Number.isFinite(net) && Number.isFinite(netInput) && netInput > 0
  ? Math.abs(net / netInput * 100) : null;
 const netDetail = [];
 if (Number.isFinite(pct)) netDetail.push(net === 0 ? "No net size change" : `${pct.toFixed(1)}% ${net < 0 ? "growth" : "reduction"}`);
 if (measured != null) netDetail.push(`${measured}/${count} jobs with both sizes`);
 const summaryCards = [
  ["Filtered Jobs", String(sum.total_jobs ?? d.total ?? 0), `Remux: ${sum.remux_count || 0} · SW Fallback: ${sum.fallback_count || 0}`],
  [measured != null && measured < count ? "Recorded Volume" : "Volume Processed", fmtBytes(sum.total_input_bytes), `Output: ${fmtBytes(sum.total_output_bytes)}`],
  [net < 0 ? "Net Growth" : "Net Saved", fmtBytes(Number.isFinite(net) ? Math.abs(net) : null), netDetail.join(" · ") || "—"],
  ["Avg SSIM", sum.avg_ssim != null ? Number(sum.avg_ssim).toFixed(4) : "—", "Measured encodes"]
 ];
 // Compare exactly the visible summary strings, not unrelated history fields.
 const summaryKey = JSON.stringify(summaryCards);
 let kpi = root.querySelector(".history-kpi-grid");
 if (!kpi || kpi.dataset.historySummary !== summaryKey) {
  kpi = el("section", "kpi-grid history-kpi-grid");
  kpi.dataset.historySummary = summaryKey;
  kpi.append(...summaryCards.map(card => kpiCard(...card)));
 }
 const nodes = [kpi];
 if (Number(life.total_jobs || 0) > Number(life.retained_records || 0)) {
  const parts = [
   `Retained window: ${life.retained_records} of ${life.total_jobs} lifetime jobs (max ${life.max_records ?? 2000})`,
  ];
  if (life.total_input_bytes != null) parts.push(`Lifetime processed: ${fmtBytes(life.total_input_bytes)}`);
  if (life.total_saved_bytes != null) parts.push(`Lifetime saved: ${fmtBytes(life.total_saved_bytes)}`);
  nodes.push(el("div", "kpi-meta num spacer-bot", parts.join(" · ")));
 }
 const chartKey = JSON.stringify(Array.isArray(d.daily)
  ? d.daily.map(row => [row?.date, row?.saved_gb, row?.jobs]) : []);
 let chartCard = root.querySelector(".history-daily-chart");
 if (!chartCard || chartCard.dataset.historyChart !== chartKey) {
  chartCard = el("section", "card history-daily-chart");
  chartCard.dataset.historyChart = chartKey;
  chartCard.append(el("div", "card-label", "14-Day Daily Savings (GB)"), svgDailyChart(d.daily));
 }
 const toolbarKey = JSON.stringify([frozenQs, fac.presets || [], fac.codecs || [], fac.categories || []]);
 let bar = root.querySelector(".history-toolbar"), qIn = bar?.querySelector(".history-search");
 if (!bar || bar.dataset.historyToolbar !== toolbarKey || !qIn) {
  bar = el("div", "toolbar spacer-top history-toolbar");
  bar.dataset.historyToolbar = toolbarKey;
  qIn = el("input", "grow history-search");
  qIn.type = "search"; qIn.placeholder = "Search filename, preset, codec…";
  qIn.setAttribute("aria-label", "Search encode history");
  qIn.value = S.hist.searchDraft ?? S.hist.q;
  const hasCommittedFilters = () => Boolean(S.hist.q || S.hist.preset || S.hist.codec || S.hist.category || S.hist.sort !== "newest");
  const hasFilters = () => hasCommittedFilters() || Boolean(qIn.value);
  qIn.addEventListener("input", () => {
   S.hist.searchDraft = qIn.value;
   resetBtn.disabled = !hasFilters();
  });
  // Keep the unsubmitted text separate from the query used for results/export.
  const runSearch = () => {
   S.hist.searchDraft = qIn.value;
   S.hist.q = qIn.value; S.hist.page = 1; resetBtn.disabled = !hasFilters(); return refresh();
  };
  const mkSel = (lbl, opts, cur, cb) => {
   const s = el("select"); s.setAttribute("aria-label", lbl); s.add(new Option(lbl, ""));
   for (const o of opts || []) s.add(new Option(lbl === "All categories" && DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges && o === "nsfw" ? "Hidden category" : o, o));
   if (cur && !(opts || []).includes(cur)) {
    const visible = lbl === "All categories" && DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges && cur === "nsfw" ? "Hidden category" : cur;
    s.add(new Option(`${visible} (no retained matches)`, cur));
   }
   s.value = cur || "";
   s.addEventListener("change", () => { cb(s.value); runSearch(); });
   return s;
  };
  const sortS = el("select"); sortS.setAttribute("aria-label", "Sort order");
  for (const [k, l] of [["newest", "Sort: Newest"], ["saved_pct", "Sort: Saved %"], ["size", "Sort: Input Size"], ["ssim", "Sort: SSIM"]]) {
   const o = new Option(l, k); o.selected = S.hist.sort === k; sortS.add(o);
  }
  sortS.addEventListener("change", () => { S.hist.sort = sortS.value; runSearch(); });
  qIn.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.isComposing) runSearch(); });
  const presetS = mkSel("All presets", fac.presets, S.hist.preset, (v) => (S.hist.preset = v));
  const codecS = mkSel("All codecs", fac.codecs, S.hist.codec, (v) => (S.hist.codec = v));
  const categoryS = mkSel("All categories", fac.categories, S.hist.category, (v) => (S.hist.category = v));
  const resetBtn = btn("Reset filters", () => {
   if (!hasFilters()) return;
   const committed = hasCommittedFilters();
   Object.assign(S.hist, {q:"", searchDraft:"", preset:"", codec:"", category:"", sort:"newest"});
   qIn.value = presetS.value = codecS.value = categoryS.value = "";
   sortS.value = "newest";
   resetBtn.disabled = true;
   // Clearing an unsubmitted draft alone must not replace the current results.
   if (committed) { S.hist.page = 1; return refresh(); }
  }, "btn sm history-reset", () => !hasFilters());
  resetBtn.disabled = !hasFilters();
  bar.append(qIn, presetS, codecS, categoryS, sortS,
   btn("Search", runSearch, "btn sm primary"), resetBtn);
 }
 // Keep one semantic table on desktop and label every metric for its narrow card layout.
 const historyCell = (label, ...content) => {
  const td = el("td", "history-metric");
  const heading = el("span", "history-cell-label", label);
  heading.setAttribute("aria-hidden", "true");
  td.append(heading, ...content);
  return td;
 };
 const rowSignature = JSON.stringify([items, d.job_timeline_enabled === true, d.storyboard_enabled === true]);
 const reuseTable = items.length > 0 && oldTable?.dataset.historyViewport === viewportKey
  && HISTORY_TABLE_SIGNATURES.get(oldTable) === rowSignature;
 const priorStoryboards = oldTable && HISTORY_STORYBOARDS.get(oldTable);
 const nextStoryboards = new Map();
 const tbl = reuseTable ? oldTable : items.length ? makeTable(["Job", "Preset / Codec", "Size", "Saved", "SSIM", "Encode Time", "Completed"], items.map((r, idx) => {
  const tr = el("tr"), nm = el("td", "cell-name history-job" + (r.history_id ? " has-media" : "")), tags = el("div", "cell-sub history-actions");
  if (thumbKeys[idx]) tr.dataset.historyRow = thumbKeys[idx];
  nm.append(el("div", "history-name", r.name || "—"));
  if (r.history_id) {
   tags.append(btn("Watch", () => watch(r), "btn xs primary"), downloadLink(r.history_id));
   if (d.job_timeline_enabled === true) tags.append(btn("Timeline", () => openTimelineModal(r.history_id, r), "btn xs ghost"));
   nm.prepend(historyThumb(r, tags, thumbKeys[idx]));
   if (d.storyboard_enabled === true) {
    const key = JSON.stringify([thumbKeys[idx], r.history_id, r.timestamp]);
    const previous = viewport && priorStoryboards?.get(key);
    if (previous?.isPinned()) {
     previous.mount(nm, tags);
     priorStoryboards.delete(key);
     nextStoryboards.set(key, previous);
    } else nextStoryboards.set(key, attachStoryboardHover(nm, r.history_id, tags));
   }
  }
  if (r.category) tags.append(r.category === "nsfw" ? el("span", "pill crit", "🔞 NSFW") : el("span", "pill info", r.category));
  if (r.remuxed) tags.append(el("span", "pill ok", "Remux"));
  if (r.fallback) tags.append(el("span", "pill warn", "SW Fallback"));
  if (r.quality_retry) tags.append(el("span", "pill info", "Quality Retry"));
  if (r.size_guard_note) tags.append(el("span", "pill warn", r.size_guard_note));
  const qualityWarning = historyQualityWarning(r);
  if (qualityWarning) tags.append(el("span", "pill crit", qualityWarning));
  const autoSubBadge = historyAutosubBadge(r.auto_sub);
  if (autoSubBadge) tags.append(el("span", "pill " + autoSubBadge[0], autoSubBadge[1]));
  if (tags.childElementCount) nm.append(tags);
  tr.append(nm,
   historyCell("Preset / Codec", el("div", "", r.preset || "default"), el("div", "kpi-meta mono", r.codec || "—")),
   historyCell("Size", el("div", "num", `${fmtBytes(r.input_bytes)} → ${fmtBytes(r.output_bytes)}`)),
   historyCell("Saved", el("div", "num", fmtNum(r.saved_pct, "%", 1))),
   historyCell("SSIM", el("div", "num", fmtNum(r.ssim, "", 3))),
   historyCell("Encode Time", el("div", "num", fmtDur(r.encode_seconds))),
   historyCell("Completed", el("div", "num", fmtTime(r.timestamp))));
  return tr;
 })) : el("div", "empty-state", "No encode history matches the selected filters.");
 if (!reuseTable) stopHistoryStoryboards(oldTable);
 if (items.length && !reuseTable) {
  if (nextStoryboards.size) HISTORY_STORYBOARDS.set(tbl, nextStoryboards);
  tbl.classList.add("history-table");
  tbl.dataset.historyViewport = viewportKey;
  HISTORY_TABLE_SIGNATURES.set(tbl, rowSignature);
 }
 const pages = Math.max(1, Math.ceil((d.total || 0) / 50));
 let pager = root.querySelector(".history-pager");
 let pageState = pager && HISTORY_PAGER_STATE.get(pager);
 if (!pageState) {
  pager = el("div", "pager history-pager");
  const pb = el("div", "cell-actions"), label = el("span", "kpi-meta num");
  label.setAttribute("aria-live", "polite");
  pageState = { label, page: d.page, pages };
  const navigate = target => {
   // The visible page is authoritative until new results arrive. Repeated
   // taps must not advance past an outstanding request's target.
   if (!Number.isInteger(target) || target < 1 || target > pageState.pages || S.hist.page === target) return;
   S.hist.page = target;
   return refresh();
  };
  pageState.prev = btn("Previous", () => navigate(pageState.page - 1), "btn sm", () => pageState.page <= 1);
  pageState.next = btn("Next", () => navigate(pageState.page + 1), "btn sm", () => pageState.page >= pageState.pages);
  const jump = pageState.jump = el("input", "history-page-jump num");
  jump.type = "number"; jump.min = "1"; jump.step = "1";
  jump.setAttribute("aria-label", "Jump to history page");
  const targetPage = () => /^\d+$/.test(jump.value) ? Number(jump.value) : NaN;
  const canJump = () => {
   const target = targetPage();
   return Number.isInteger(target) && target >= 1 && target <= pageState.pages && target !== S.hist.page;
  };
  const goToPage = () => {
   if (canJump()) {
    const task = navigate(targetPage());
    pageState.go.disabled = !canJump();
    return task;
   }
  };
  pageState.go = btn("Go", goToPage, "btn sm history-page-go", () => !canJump());
  pageState.syncJump = () => { pageState.go.disabled = !canJump(); };
  jump.addEventListener("input", pageState.syncJump);
  jump.addEventListener("keydown", e => { if (e.key === "Enter" && !e.isComposing) goToPage(); });
  const jumpLabel = el("label", "history-page-control", "Page");
  jumpLabel.append(jump);
  pb.append(pageState.prev, jumpLabel, pageState.go, pageState.next);
  pager.append(label, pb);
  HISTORY_PAGER_STATE.set(pager, pageState);
 }
 // Keep a number being edited across same-page reloads, but reconcile it
 // to the server's confirmed page after navigation or a changed filter.
 if (pageState.jumpQuery !== frozenQs || pageState.page !== d.page) {
  pageState.jump.value = String(d.page);
  pageState.jumpQuery = frozenQs;
 }
 pageState.page = d.page; pageState.pages = pages;
 pageState.jump.max = String(pages);
 pageState.jump.disabled = pages <= 1;
 pageState.syncJump();
 const pageLabel = `Page ${d.page} of ${pages} (${d.total || 0} total)`;
 if (pageState.label.textContent !== pageLabel) pageState.label.textContent = pageLabel;
 pageState.prev.disabled = d.page <= 1 || pageState.prev.dataset.queueBusy === "true";
 pageState.next.disabled = d.page >= pages || pageState.next.dataset.queueBusy === "true";
 nodes.push(root.querySelector(".operations-analytics") || operationsAnalyticsCard(), chartCard, bar, tbl, pager);
 if (d.analytics) nodes.push(analyticsCard(d.analytics));
 else if (d.secondaryPending) {
  // Keep the independently loaded analytics panel readable during a poll.
  nodes.push(root.querySelector(".secondary-panel") || secondaryPanelPlaceholder("preset efficiency"));
 }
 if (bar.parentNode === root || tbl.parentNode === root) {
  // Keep unchanged controls and rows mounted. A poll with identical history
  // doesn't need to recreate 50 rows, restart thumbnail views, or steal focus.
  const wanted = new Set(nodes);
  for (const child of Array.from(root.children)) if (!wanted.has(child)) child.remove();
  nodes.forEach((node, index) => {
   const current = root.children[index];
   if (current !== node) root.insertBefore(node, current || null);
  });
 } else {
  root.replaceChildren(...nodes);
 }
 if (viewport && items.length) {
  // A background refresh can replace the native table and insert new
  // records above the reader. Restore only the same filter/page's position.
  tbl.scrollLeft = viewport.left;
  if (viewport.anchor) {
   const row = Array.from(tbl.querySelectorAll("tbody tr")).find(r => r.dataset.historyRow === viewport.anchor.id);
   if (row) {
    const correction = row.getBoundingClientRect().top - viewport.anchor.top;
    if (Math.abs(correction) > 0.5) window.scrollTo({left:window.scrollX, top:window.scrollY + correction, behavior:"instant"});
   }
  }
 }
 if (searchFocused && previousSearch !== qIn) {
  qIn.focus({preventScroll:true});
  if (Number.isInteger(selection[0]) && Number.isInteger(selection[1])) qIn.setSelectionRange(...selection);
 }
}

async function openTimelineModal(jobId, historyResult = null) {
 const dialog = studio("Job Lifecycle Time Machine");
 const body = el("div", "timeline-list");
 dialog.append(body);
 let closed = false, active = null;
 dialog.addEventListener("close", () => {
  closed = true;
  active?.abort();
 }, { once: true });
 async function load() {
  if (closed || active) return;
  const controller = new AbortController();
  active = controller;
  const status = el("p", "kpi-meta", "Loading timeline…");
  status.setAttribute("role", "status");
  body.replaceChildren(status);
  try {
   const snap = await reqSnapshot("/api/timelines?job_id=" + encodeURIComponent(jobId), controller.signal);
   if (closed || controller.signal.aborted) return;
   if (!snap || !Array.isArray(snap.items)) throw new Error("Could not load timeline.");
   if (snap.available === false) throw new Error("Timeline storage is temporarily unavailable. Try again.");
   body.replaceChildren();
   // Retained delivery is stronger evidence than legacy link metadata.
   // Old metadata can be missing or stale even though the receipt remains.
   const item = snap.items.find(r => r?.job_id === jobId)
    || snap.items.find(r => Array.isArray(r?.events) && r.events.some(ev => ev?.stage === "delivered" && ev.history_id === jobId))
    || snap.items.find(r => r && (r.meta?.history_id === jobId || (Array.isArray(r.meta?.history_ids) && r.meta.history_ids.includes(jobId))));
   if (!item) {
    body.append(el("p", "kpi-meta", snap.enabled ? "No retained timeline for this job yet." : "Timeline recording is off (enable job_timeline_enabled)."));
    if (snap.enabled) body.append(btn("Retry", load, "btn sm"));
    return dialog;
   }
   // Only confirmed delivery events carry an exact History identity.
   // Encoding passes and background uploads can overlap; a slice between
   // two delivery events would not establish ownership of the other stages.
   const result = historyResult?.history_id === jobId ? historyResult : null;
   const linkedResult = Boolean(result || item.job_id !== jobId);
   let wholeJob = !linkedResult;
   const events = Array.isArray(item.events) ? item.events.filter(ev => ev && typeof ev.stage === "string") : [];
   const eventTime = value => {
    const text = typeof value === "string" ? value.trim() : "";
    const seconds = typeof value === "number" ? value
     : /^\d+(?:\.\d+)?$/.test(text) ? Number(text)
     : /^\d{4}-\d{2}-\d{2}(?:T|$)/.test(text) ? Date.parse(text) / 1000 : NaN;
    return Number.isFinite(seconds) && seconds > 0 && Number.isFinite(new Date(seconds * 1000).getTime()) ? seconds : null;
   };
   const times = events.map(event => ({event, time: eventTime(event.ts)}));
   const chronological = times.every(entry => entry.time !== null);
   // Direct observations may be appended late by overlapping pipeline
   // stages. Sort only when every timestamp is known; otherwise preserve
   // recorded order rather than inventing positions for unknown events.
   const ordered = chronological ? times.slice().sort((a, b) => a.time - b.time).map(entry => entry.event) : events;
   const durationText = value => {
    if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return "—";
    const ms = Number(value);
    if (!Number.isFinite(ms) || ms < 0 || ms > Number.MAX_SAFE_INTEGER) return "—";
    if (ms < 1000) return ms + "ms";
    const rounded = Math.round(ms);
    const seconds = (rounded % 60000) / 1000;
    const minutes = Math.floor(rounded / 60000) % 60;
    const hours = Math.floor(rounded / 3600000);
    return (hours ? hours + "h " + minutes + "m " : minutes ? minutes + "m " : "") + seconds + "s";
   };
   // Gallery receipts are job-level, and each event has its own outcome.
   // A later result's metadata must never relabel an earlier gallery event.
   const galleryOutcomes = new Map([
    ["sent", ["ok", "Gallery sent"]],
    ["degraded", ["warn", "Gallery sent (low-memory mode)"]],
    ["skipped:quiet_mode", ["info", "Skipped: quiet mode"]],
    ["skipped:missing_output", ["warn", "Skipped: output unavailable"]],
    ["skipped:ram_gate_deferred", ["warn", "Skipped: memory pressure"]],
    ["failed:empty_extraction", ["crit", "Failed: no screenshots"]],
    ["failed:upload_failed", ["crit", "Failed: gallery upload"]],
    ["failed:exception", ["crit", "Failed: gallery processing"]],
   ]);
   const appendEvent = ev => {
    const metric = (value, unit) => {
     if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return "—";
     return Number.isFinite(Number(value)) && Number(value) >= 0 ? value + unit : "—";
    };
    const timestamp = eventTime(ev.ts);
    const when = timestamp === null ? " · Timestamp unavailable" : " · " + fmtTime(timestamp, true);
    // Only display the fixed diagnostic labels produced by confirmed stages.
    const receipt = ["Fresh input acquired", "Cached input reused", "Downloaded checkpoint reused", "Final output validation passed"].includes(ev.detail)
     ? " · " + ev.detail : "";
    const row = el("div", "timeline-row");
    row.append(el("div", "timeline-metrics", `${ev.stage} · ${durationText(ev.duration_ms)} · RAM ${metric(ev.peak_ram_mb, "MB")} · ${metric(ev.avg_fps, " fps")}${ev.ffmpeg_args_hash ? " [" + ev.ffmpeg_args_hash + "]" : ""}${when}${receipt}`));
    if (ev.stage === "gallery") {
     const [tone, label] = galleryOutcomes.get(ev.detail) || ["info", "Gallery outcome unknown"];
     row.append(el("span", "pill " + tone, label));
    }
    body.append(row);
   };
   function renderScope() {
    body.replaceChildren();
    if (linkedResult) {
     const toggle = btn(wholeJob ? "Show selected result" : "Show whole job", () => {
      wholeJob = !wholeJob;
      renderScope();
     }, "btn sm");
     body.append(toggle);
    }
    if (!wholeJob) {
     body.append(el("strong", "", "Selected History result"));
     if (result) {
      const meta = [result.preset ? "Preset " + result.preset : "", result.crf != null ? "CRF " + result.crf : ""].filter(Boolean);
      if (meta.length) body.append(el("p", "kpi-meta", meta.join(" · ")));
      const autoSubBadge = historyAutosubBadge(result.auto_sub);
      if (autoSubBadge) body.append(el("span", "pill " + autoSubBadge[0], autoSubBadge[1]));
     }
     const delivery = ordered.filter(ev => ev.stage === "delivered" && ev.history_id === jobId);
     if (delivery.length) delivery.forEach(appendEvent);
     else body.append(el("p", "kpi-meta", "This result's delivery event is no longer retained or was not recorded."));
     body.append(el("p", "kpi-meta", "Other stages are recorded at job level and may belong to another output."));
     return;
    }
    body.append(el("strong", "", "Whole job · all retained stages"));
    if (ordered.length) {
     body.append(el("p", "kpi-meta", chronological ? "Chronological order · local time" : "Recorded order · some timestamps unavailable"));
     ordered.forEach(appendEvent);
    } else body.append(el("p", "kpi-meta", "No retained stage events for this job."));
    const replayPreset = el("input"); replayPreset.placeholder = item.meta?.preset || "preset";
    const replayCrf = el("input"); replayCrf.placeholder = item.meta?.crf != null ? String(item.meta.crf) : "crf";
    const replayBtn = btn("Replay with Preset/CRF", async () => {
     await req("/api/timelines/replay", { job_id: item.job_id, preset: replayPreset.value, crf: replayCrf.value });
     toast("Replay spec prepared", "ok");
    }, "btn sm primary");
    const row = el("div", "cell-actions"); row.append(replayPreset, replayCrf, replayBtn);
    body.append(row);
   }
   renderScope();
  } catch (e) {
   if (!closed && !controller.signal.aborted) {
    const error = el("p", "kpi-meta", e.message || "Could not load timeline");
    error.setAttribute("role", "alert");
    body.replaceChildren(error, btn("Retry", load, "btn sm"));
   }
  } finally {
   if (active === controller) active = null;
  }
 }
 await load();
 return dialog;
}

async function openWrappedModal(period = "weekly") {
 const dialog = studio("Enc-v2 Wrapped");
 const actions = el("div", "toolbar"), status = el("p", "kpi-meta");
 status.setAttribute("role", "status");
 const body = el("div", "wrapped-body");
 const selectors = new Map();
 let selected = period === "monthly" ? "monthly" : "weekly", active = null, closed = false;
 let deadline = null;
 const clearDeadline = () => {
  if (deadline !== null) clearTimeout(deadline);
  deadline = null;
 };
 const cancelActive = () => {
  clearDeadline();
  const previous = active;
  active = null;
  previous?.removeAttribute("src");
 };
 const retry = btn("Retry", () => load(selected), "btn sm");
 retry.hidden = true;
 function load(next) {
  if (closed) return;
  selected = next;
  for (const [value, button] of selectors) {
   button.setAttribute("aria-pressed", String(value === selected));
  }
  retry.hidden = true;
  status.textContent = "Preparing report…";
  cancelActive();
  const img = el("img", "wrapped-card-img");
  active = img;
  img.alt = `Enc-v2 ${selected} Wrapped visual summary card`;
  img.hidden = true;
  img.addEventListener("load", () => {
   if (closed || active !== img) return;
   clearDeadline();
   img.hidden = false;
   status.textContent = "";
  }, { once: true });
  img.addEventListener("error", () => {
   if (closed || active !== img) return;
   cancelActive();
   status.textContent = "Could not load Wrapped report.";
   retry.hidden = false;
  }, { once: true });
  const params = new URLSearchParams({period: selected});
  if (DASHBOARD_PRIVACY.dashboard_hide_filenames) params.set("hide_filename", "1");
  deadline = setTimeout(() => {
   if (closed || active !== img || deadline === null) return;
   cancelActive();
   status.textContent = "Wrapped report timed out. Try again.";
   retry.hidden = false;
  }, 20000);
  img.src = "/api/wrapped.png?" + params.toString();
  body.replaceChildren(img);
 }
 for (const [value, label] of [["weekly", "Weekly"], ["monthly", "Monthly"]]) {
  const button = btn(label, () => { if (value !== selected) load(value); }, "btn sm");
  selectors.set(value, button);
  actions.append(button);
 }
 actions.append(retry);
 dialog.append(actions, status, body);
 dialog.addEventListener("close", () => {
  closed = true;
  cancelActive();
 }, { once: true });
 load(selected);
 return dialog;
}

function attachStoryboardHover(targetEl, historyId, actions = null) {
 if (!targetEl || !historyId) return;
 let strip = null, pinned = false, shown = false, state = "idle", notice = null, deadline = null;
 const clearDeadline = () => {
  if (deadline !== null) clearTimeout(deadline);
  deadline = null;
 };
 const updateNotice = () => {
  notice?.remove();
  notice = null;
  if (!shown || state === "loaded" || state === "idle") return;
  notice = el("div", "storyboard-notice");
  const failed = state === "error";
  const message = el("p", "kpi-meta", failed ? "Could not load storyboard." : "Loading storyboard…");
  message.setAttribute("role", failed ? "alert" : "status");
  notice.append(message);
  if (failed) notice.append(btn("Retry storyboard", show, "btn xs"));
  targetEl.append(notice);
 };
 const show = () => {
  if (!targetEl) return;
  shown = true;
  if (!strip) {
   const img = el("img", "storyboard-strip");
   strip = img;
   state = "loading";
   img.alt = "History storyboard strip";
   img.loading = "lazy";
   img.addEventListener("load", () => {
    if (strip !== img) return;
    clearDeadline();
    state = "loaded";
    updateNotice();
   }, {once:true});
   img.addEventListener("error", () => {
    if (strip !== img) return;
    clearDeadline();
    img.remove();
    strip = null;
    state = "error";
    updateNotice();
   }, {once:true});
   targetEl.append(img);
   img.src = `/api/history/storyboard/${encodeURIComponent(historyId)}`;
  }
  if (strip && !strip.parentNode) targetEl.append(strip);
  if (strip && state === "loading" && deadline === null) {
   const pending = strip;
   deadline = setTimeout(() => {
    if (!shown || strip !== pending || state !== "loading") return;
    deadline = null;
    strip = null;
    pending.removeAttribute("src");
    pending.remove();
    state = "error";
    updateNotice();
   }, 20000);
  }
  updateNotice();
  toggle?.setAttribute("aria-expanded", "true");
 };
 const hide = () => {
  shown = false;
  clearDeadline();
  if (strip && strip.parentNode) strip.remove();
  updateNotice();
  toggle?.setAttribute("aria-expanded", "false");
 };
 const toggle = actions ? btn("Storyboard", () => {
  if (!targetEl) return;
  pinned = !pinned;
  toggle.setAttribute("aria-pressed", String(pinned));
  if (pinned) show();
  else hide();
 }, "btn xs ghost") : null;
 if (toggle) {
  toggle.setAttribute("aria-expanded", "false");
  toggle.setAttribute("aria-pressed", "false");
 }
 const mount = (nextTarget, nextActions) => {
  targetEl = nextTarget;
  if (toggle) nextActions.append(toggle);
  // Move the existing image and deadline together; no fresh request is
  // needed when an unrelated completion changes the visible History page.
  if (shown && strip) targetEl.append(strip);
  updateNotice();
  // Ignore pointer events from an old cell after the controller moves.
  nextTarget.addEventListener("pointerenter", event => {
   if (targetEl === nextTarget && event?.pointerType !== "touch") show();
  });
  nextTarget.addEventListener("pointerleave", () => {
   if (targetEl === nextTarget && !pinned) hide();
  });
 };
 const dispose = () => {
  hide();
  const oldStrip = strip;
  strip = null;
  if (oldStrip) oldStrip.removeAttribute("src");
  targetEl = null;
 };
 mount(targetEl, actions);
 return { isPinned: () => pinned, mount, dispose };
}

export { parseExportedMediaList, previewExportedMediaList, downloadLink, HISTORY_THUMB_TILES, HISTORY_THUMB_TILE_LIMIT, WATCH_POSITIONS, WATCH_POSITION_LIMIT, HISTORY_THUMB_PENDING, HISTORY_THUMB_ENTRIES, historyThumbObserver, activeHistoryThumb, historyWatchCount, pumpHistoryThumbs, releaseHistoryThumb, observeHistoryThumb, disposeHistoryThumb, interruptHistoryThumb, stopHistoryThumbWork, pruneHistoryThumbTiles, historyThumb, watch, exportHistoryCsv, HISTORY_TABLE_SIGNATURES, renderHistory, openTimelineModal, openWrappedModal, attachStoryboardHover, stopHistoryStoryboards };
