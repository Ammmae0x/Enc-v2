import { req } from "./api.js";
import { clearTelegramTheme } from "./store.js";

const NS = "http://www.w3.org/2000/svg";
const $ = (id) => document.getElementById(id);
// Strict CSP DOM builders (createElement / textContent / createElementNS only)
const el = (tag, cls, text) => {
 const n = document.createElement(tag);
 if (cls) n.className = cls;
 if (text != null) n.textContent = String(text);
 return n;
};
const svg = (tag, attrs) => {
 const n = document.createElementNS(NS, tag);
 if (attrs) for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
 return n;
};
const btn = (label, fn, cls = "btn", disabledWhen = null) => {
 const b = el("button", cls, label);
 b.type = "button";
 b.addEventListener("click", async () => {
  b.disabled = true;
  if (disabledWhen) b.dataset.queueBusy = "true";
  try { await fn(); } catch (e) { toast(e.message || "Action failed", "err"); }
  finally {
   if (disabledWhen) delete b.dataset.queueBusy;
   b.disabled = disabledWhen ? Boolean(disabledWhen()) : false;
  }
 });
 return b;
};
const makeTable = (headers, rows) => {
 const panel = el("div", "panel table-wrap");
 const t = el("table"), th = el("thead"), hr = el("tr"), tb = el("tbody");
 for (const h of headers) hr.append(el("th", "", h));
 th.append(hr);
 for (const r of rows) tb.append(r);
 t.append(th, tb);
 panel.append(t);
 return panel;
};
const kpiCard = (lbl, val, meta) => {
 const c = el("article", "card");
 c.append(el("div", "card-label", lbl), el("div", "kpi-val num", val), el("div", "kpi-meta num", meta));
 return c;
};
const ICONS = {
 overview: "M3 13h8V3H3v10zm0 8h8v-6H3v6zm10 0h8V11h-8v10zm0-18v6h8V3h-8z",
 live: "M2 12s3.5-6.5 10-6.5S22 12 22 12s-3.5 6.5-10 6.5S2 12 2 12zm10-3a3 3 0 1 0 0 6 3 3 0 0 0 0-6z",
 queue: "M4 6h16v2H4V6zm0 5h16v2H4v-2zm0 5h10v2H4v-2zm13 0l4 2.5-4 2.5v-5z",
 presets: "M4 21v-7m0-4V3m8 18v-9m0-4V3m8 18v-5m0-4V3M2 14h4m4-6h4m4 8h4",
 autorules: "M6 3v6a3 3 0 0 0 3 3h6a3 3 0 0 1 3 3v6m0 0l-3-3m3 3l3-3M6 3L3 6m3-3l3 3",
 rss: "M4 11a9 9 0 0 1 9 9M4 4a16 16 0 0 1 16 16M5 19a1 1 0 1 0 0 .01",
 history: "M4 19h16M7 16V9m5 7V5m5 11v-4",
 quarantine: "M12 3l9 16H3L12 3zm0 6v4m0 3h.01",
 ops: "M4 5h16v14H4V5zm3 4l3 3-3 3m5 0h5",
 settings: "M9.59 5.38L10.34 2.60L13.66 2.60L14.41 5.38L16.53 6.60L19.32 5.86L20.97 8.73L18.94 10.78L18.94 13.22L20.97 15.27L19.32 18.14L16.53 17.40L14.41 18.62L13.66 21.40L10.34 21.40L9.59 18.62L7.47 17.40L4.68 18.14L3.03 15.27L5.06 13.22L5.06 10.78L3.03 8.73L4.68 5.86L7.47 6.60ZM12 8.7a3.3 3.3 0 1 0 0 6.6 3.3 3.3 0 0 0 0-6.6Z",
 more: "M5 12h.01M12 12h.01M19 12h.01",
};
const STROKE_ICONS = new Set(["live", "presets", "autorules", "rss", "history", "quarantine", "ops", "settings", "more"]);
const icon = (name) => {
 const st = STROKE_ICONS.has(name);
 const s = svg("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" });
 s.append(svg("path", { d: ICONS[name] || ICONS.overview, fill: st ? "none" : "currentColor", stroke: st ? "currentColor" : "none", "stroke-width": st ? "1.9" : "0", "stroke-linecap": "round", "stroke-linejoin": "round" }));
 return s;
};
// Formatters
// Only actual numbers and nonblank legacy numeric strings represent measurements.
const metricNumber = value => {
 if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return null;
 const n = Number(value);
 return Number.isFinite(n) ? n : null;
};
// Do not infer RAM headroom from missing or malformed percentage telemetry.
const ramUsagePct = memory => {
 const value = metricNumber(memory?.pct);
 return value != null && value >= 0 && value <= 100 ? value : null;
};
// A failed disk sample is not zero capacity or zero utilization. Derive
// missing values only from two measured, consistent byte counts.
const diskDisplayMetrics = disk => {
 const used = metricNumber(disk?.used_bytes), limit = metricNumber(disk?.limit_bytes);
 const knownPair = used != null && used >= 0 && limit != null && limit > 0 && used <= limit;
 const measuredPct = metricNumber(disk?.pct), measuredFree = metricNumber(disk?.free_bytes);
 return {
  pct: measuredPct != null && measuredPct >= 0 && measuredPct <= 100 ? measuredPct : knownPair ? 100 * used / limit : null,
  free: measuredFree != null && measuredFree >= 0 ? measuredFree : knownPair ? limit - used : null,
 };
};
const fmtBytes = (b) => {
 const n = metricNumber(b);
 if (n == null) return "—";
 const neg = n < 0;
 let v = Math.abs(n), i = 0;
 const u = ["B", "KB", "MB", "GB", "TB"];
 while (v >= 1000 && i < u.length - 1) { v /= 1000; i++; }
 return (neg ? "-" : "") + v.toFixed(i === 0 ? 0 : v >= 100 ? 1 : 2) + " " + u[i];
};
const fmtDur = (sec) => {
 const n = metricNumber(sec);
 if (n == null || n < 0) return "—";
 const t = Math.round(n), h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = t % 60;
 const p = (n) => String(n).padStart(2, "0");
 return h > 0 ? `${p(h)}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
};
const fmtTime = (v, withSeconds = false) => {
 if (typeof v !== "number" && (typeof v !== "string" || !v.trim())) return "—";
 const num = typeof v === "number" ? v : (typeof v === "string" && /^\d+(?:\.\d+)?$/.test(v.trim()) ? Number(v.trim()) : NaN);
 const d = Number.isFinite(num) ? new Date(num * 1000) : new Date(v);
 return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", ...(withSeconds ? {second:"2-digit"} : {}) });
};
const fmtNum = (v, suf = "", dig = 2) => {
 const n = metricNumber(v);
 return n == null ? "—" : n.toFixed(dig) + suf;
};
const titleCase = (s) => String(s || "").replaceAll("_", " ").replace(/\b\w/g, (c) => c.toUpperCase());
const tone = (pct) => (pct >= 88 ? "tone-crit" : pct >= 75 ? "tone-warn" : "tone-ok");
const safePct = (pct) => { const n = Number(pct); return Number.isFinite(n) ? Math.max(0, Math.min(100, n)) : 0; };
// Pure SVG Charts & Gauges
const toast = (msg, kind = "info") => {
 const stack = $("toast-stack"), node = el("div", "toast " + kind);
 const close = el("button", "toast-close", "×");
 close.type = "button";
 close.setAttribute("aria-label", "Dismiss");
 const rm = () => { if (node.parentNode) node.remove(); };
 close.addEventListener("click", rm);
 node.append(el("div", "toast-msg", msg), close);
 stack.append(node);
 while (stack.children.length > 4) stack.firstElementChild.remove();
 setTimeout(rm, kind === "err" ? 6500 : 4200);
};
const overlayHomes = new WeakMap();
function showOverlay(overlay) {
 const dialogs = document.querySelectorAll("dialog[open]");
 const parent = dialogs[dialogs.length - 1];
 if (parent && !parent.contains(overlay)) {
  overlayHomes.set(overlay, overlay.parentNode);
  parent.append(overlay);
 }
 overlay.hidden = false;
}
function hideOverlay(overlay) {
 overlay.hidden = true;
 const home = overlayHomes.get(overlay);
 if (home) { home.append(overlay); overlayHomes.delete(overlay); }
}
function restoreFocus(opener) {
 if (opener?.isConnected !== false) opener?.focus?.({preventScroll:true});
}
function trapOverlayFocus(e, overlay) {
 if (e.key !== "Tab" || !overlay) return;
 const focusable = [...overlay.querySelectorAll(
  'button:not(:disabled), a[href], input:not(:disabled):not([type="hidden"]), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])'
 )].filter(node => node.getClientRects().length);
 if (!focusable.length) { e.preventDefault(); return; }
 const index = focusable.indexOf(document.activeElement);
 if (index < 0 || (e.shiftKey ? index === 0 : index === focusable.length - 1)) {
  e.preventDefault();
  focusable[e.shiftKey ? focusable.length - 1 : 0].focus();
 }
}
let modalRes = null, prevFocus = null;
const closeModal = (val) => {
 hideOverlay($("confirm-modal"));
 restoreFocus(prevFocus);
 prevFocus = null;
 if (modalRes) { const r = modalRes; modalRes = null; r(val); }
};
const confirmDialog = ({ title, body, confirmText = "Confirm", danger = false }) => {
 if (modalRes) closeModal(false);
 prevFocus = document.activeElement;
 $("modal-title").textContent = title;
 $("modal-body").textContent = body;
 const c = $("modal-confirm");
 c.textContent = confirmText;
 c.className = danger ? "btn danger" : "btn primary";
 showOverlay($("confirm-modal"));
 (danger ? $("modal-cancel") : c).focus();
 return new Promise((r) => { modalRes = r; });
};
let inspectController, inspectOpener;
const closeInspect = () => {
 inspectController?.abort();
 hideOverlay($("inspect-modal"));
 restoreFocus(inspectOpener);
 inspectOpener = null;
};
let moreTrigger = null;
// The mobile More sheet is a modal navigation surface. Keep its focus
// inside the sheet and restore the opener after any dismissal.
const setMoreOpen = open => {
 const sheet = $("more-sheet");
 if (sheet.hidden === !open) return;
 sheet.hidden = !open;
 moreTrigger?.setAttribute("aria-expanded", String(open));
 if (open) {
  $("more-close").focus({ preventScroll: true });
 } else if (moreTrigger?.isConnected && moreTrigger.getClientRects().length) {
  moreTrigger.focus({ preventScroll: true });
 }
};
const trapMoreFocus = e => {
 const sheet = $("more-sheet");
 if (sheet.hidden || !$("confirm-modal").hidden || !$("inspect-modal").hidden) return;
 trapOverlayFocus(e, sheet);
};
async function openInspectModal(jobId) {
 inspectController?.abort();
 const ctrl = inspectController = new AbortController();
 $("inspect-title").textContent = "Inspecting media…";
 $("inspect-body").replaceChildren(el("div", "kpi-meta", "Loading probe metadata…"));
 if ($("inspect-modal").hidden) inspectOpener = document.activeElement;
 showOverlay($("inspect-modal"));
 $("inspect-close").focus();
 let timedOut = false, onAbort;
 const stopped = new Promise((_, reject) => {
  onAbort = () => reject(Object.assign(new Error("Inspection interrupted"), { name: "AbortError" }));
  ctrl.signal.addEventListener("abort", onAbort, { once: true });
 });
 // Queue inspection can run a bounded local media probe. Do not let an
 // interrupted or stalled response strand the inspector on a mobile link.
 const deadline = setTimeout(() => { timedOut = true; ctrl.abort(); }, 30000);
 try {
  const res = await Promise.race([req("/api/queue/inspect?id=" + encodeURIComponent(jobId), undefined, ctrl.signal), stopped]);
  if (ctrl.signal.aborted) return;
  const ins = res.inspection || {}, v = ins.video || {}, ch = ins.chapters || {}, cls = ins.classification || {}, rec = ins.recommendation || {};
  $("inspect-title").textContent = res.name || "Media Inspector";
  const nodes = [];
  const topPills = el("div", "cell-sub");
  topPills.append(el("span", "pill " + (res.probed ? "ok" : "warn"), res.probed ? "Probed local file" : "Queued metadata"));
  if (cls.category) topPills.append(el("span", "pill info", `Category: ${cls.category}`));
  if (v.hdr_label) topPills.append(el("span", "pill " + (v.is_hdr ? "warn" : ""), v.hdr_label));
  if (Array.isArray(res.ladder) && res.ladder.length) topPills.append(el("span", "pill info", `Ladder: ${res.ladder.map((h) => `${h}p`).join(" / ")}`));
  nodes.push(topPills);
  const grid = el("div", "inspect-grid");
  const mkBox = (title, lines) => {
   const bx = el("div", "inspect-box");
   bx.append(el("strong", "", title));
   for (const ln of lines) bx.append(el("div", "mono", ln));
   return bx;
  };
  grid.append(
   mkBox("Video", [
    `Codec: ${v.codec || "—"} (${v.bit_depth ? `${v.bit_depth}-bit` : "—"})`,
    `Resolution: ${v.resolution || "—"} · ${v.fps ? `${v.fps} fps` : "—"}`,
    `Bitrate: ${v.bitrate_kbps ? `${v.bitrate_kbps} kbps` : "—"}${v.interlaced_hint ? " · Interlaced" : ""}`,
   ]),
   mkBox("Recommendation", [
    `Preset: ${rec.preset || res.preset || "default"} (CRF ${rec.crf ?? "—"})`,
    `Assigned: ${res.preset || "Default active"}`,
    rec.summary || res.preset_summary || "—",
    ...(rec.reason ? [rec.reason] : []),
   ]),
   mkBox(`Audio (${(ins.audio || []).length})`, (ins.audio || []).length ? ins.audio.slice(0, 5).map((a) => `${a.codec} · ${a.channels}ch · ${a.language}${a.bitrate_kbps ? ` · ${a.bitrate_kbps}k` : ""}`) : ["No probed audio streams"]),
   mkBox(`Subtitles (${(ins.subtitles || []).length})`, (ins.subtitles || []).length ? ins.subtitles.slice(0, 5).map((s) => `${s.codec} · ${s.language}${s.title ? ` (${s.title})` : ""}`) : ["No probed subtitle streams"])
  );
  const preflight = res.preflight;
  if (preflight) {
   const {output_bytes_min: low, output_bytes_max: high, encode_seconds: eta} = preflight;
   const status = preflight.ready == null ? "Unknown" : preflight.ready ? "Ready" : "Low headroom";
   grid.append(mkBox("Pre-flight estimate", [
    `Output size · ${high == null ? "Unknown" : `${fmtBytes(low)} to ${fmtBytes(high)}`}`,
    `Encode time · ${eta == null ? "Unknown" : fmtDur(eta)} (${preflight.calibration === "preset_history" ? "preset history" : "heuristic"})`,
    `Worker · ${status}`,
    `RAM · ${fmtBytes(preflight.ram_available_bytes)} available · ${fmtBytes(preflight.ram_required_bytes)} estimated`,
    `Disk · ${fmtBytes(preflight.disk_free_bytes)} free · ${fmtBytes(preflight.disk_required_bytes)} estimated`,
   ]));
  }
  const av1 = rec.av1_alternative;
  if (av1 && typeof av1 === "object" && av1.preset) {
   grid.append(mkBox("AV1 alternative (optional)", [
    `Preset: ${av1.preset} (CRF ${av1.crf ?? "—"})`,
    av1.reason || "—",
    ...(av1.comparison ? [av1.comparison] : []),
    ...(av1.caveat ? [av1.caveat] : []),
   ]));
   const choices = Array.isArray(av1.other_presets) ? av1.other_presets
    .filter((choice) => choice && typeof choice === "object" && choice.preset).slice(0, 2) : [];
   if (choices.length) grid.append(mkBox("AV1 choices (optional)", choices.flatMap((choice) => [
    `${choice.label || "Option"}: ${choice.preset} (CRF ${choice.crf ?? "—"})`,
    ...(choice.comparison ? [choice.comparison] : []),
   ])));
  }
  nodes.push(grid);
  const chLines = [`Total chapters: ${ch.count || 0}`];
  if (ch.op_ed_count) chLines.push(`OP/ED/Intro/Outro detected: ${ch.op_ed_count} (${(ch.op_ed_titles || []).slice(0, 4).join(", ")})`);
  nodes.push(mkBox("Chapters & Container", [`Duration: ${fmtDur(ins.duration)} · Size: ${fmtBytes(ins.size_bytes)}`, ...chLines]));
  $("inspect-body").replaceChildren(...nodes);
 } catch (e) {
  if (inspectController !== ctrl || $("inspect-modal").hidden || (ctrl.signal.aborted && !timedOut)) return;
  $("inspect-title").textContent = "Media Inspector";
  $("inspect-body").replaceChildren(
   el("div", "empty-state", timedOut ? "Inspection timed out. Try again." : (e.message || "Inspection failed")),
   btn("Retry", () => openInspectModal(jobId), "btn sm primary")
  );
 } finally {
  clearTimeout(deadline);
  ctrl.signal.removeEventListener("abort", onAbort);
  if (inspectController === ctrl) inspectController = null;
 }
}
// Theme
const THEME_ORDER = ["dark", "light", "dusk"];
const THEME_NAMES = {dark:"Cobalt", light:"Porcelain", dusk:"Dusk"};
const THEME_CHROME = {dark:"#10182c", light:"#ffffff", dusk:"#201823"};
const nextTheme = current => THEME_ORDER[(THEME_ORDER.indexOf(current) + 1) % THEME_ORDER.length];
const setTheme = (t, source = "manual") => {
 const v = THEME_ORDER.includes(t) ? t : "dark";
 const root = document.documentElement;
 if (source === "manual") {
  root.dataset.telegramTheme = "manual";
  clearTelegramTheme(root);
  try { localStorage.setItem("enc_telegram_theme_manual", "1"); } catch (_) {}
 }
 root.dataset.theme = v;
 const next = nextTheme(v);
 for (const button of [$("theme-toggle"), $("mb-theme-toggle")]) {
  button.textContent = next === "dark" ? "Dark" : next === "light" ? "Light" : "Dusk";
  button.title = `Current theme: ${THEME_NAMES[v]}. Switch to ${THEME_NAMES[next]}.`;
 }
 document.querySelector('meta[name="theme-color"]')?.setAttribute("content", THEME_CHROME[v]);
 if (source !== "telegram") { try { localStorage.setItem("enc_theme", v); } catch (_) {} }
};
let savedTheme = "dark";
const flipTheme = () => setTheme(nextTheme(document.documentElement.dataset.theme));
// Browser-local appearance settings. Keep these out of runtime settings,
// queue state, API calls and unsaved server-side changes.
const DISPLAY_DENSITIES = ["comfortable", "compact"];
const DISPLAY_WIDTHS = ["standard", "wide"];
const setDensity = value => {
 const density = DISPLAY_DENSITIES.includes(value) ? value : "comfortable";
 document.documentElement.dataset.density = density;
 try { localStorage.setItem("enc_density", density); } catch (_) {}
};
const setWorkspaceWidth = value => {
 const width = DISPLAY_WIDTHS.includes(value) ? value : "standard";
 document.documentElement.dataset.workspaceWidth = width;
 try { localStorage.setItem("enc_workspace_width", width); } catch (_) {}
};
function initDisplayPreferences() {
 let density = "comfortable", width = "standard";
 try { density = localStorage.getItem("enc_density") || density; width = localStorage.getItem("enc_workspace_width") || width; } catch (_) {}
 setDensity(density); setWorkspaceWidth(width);
 const trigger = $("display-toggle"), dialog = $("display-dialog");
 if (!trigger || !dialog) return;
 const status = $("display-status");
 const choices = [
  ["theme", THEME_ORDER, setTheme, "displayTheme"],
  ["density", DISPLAY_DENSITIES, setDensity, "displayDensity"],
  ["workspaceWidth", DISPLAY_WIDTHS, setWorkspaceWidth, "displayWidth"],
 ];
 const controls = choices.map(([key, values, setter, dataKey]) => ({
  key, values, setter, dataKey,
  buttons: Array.from(dialog.querySelectorAll(`[data-display-${dataKey.slice(7).toLowerCase()}]`)),
 }));
 const sync = () => {
  for (const {key,buttons,dataKey} of controls) {
   for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset[dataKey] === document.documentElement.dataset[key]));
  }
 };
 const saved = () => { sync(); if (status) status.textContent = "Appearance updated on this browser"; };
 for (const {buttons,values,setter,dataKey} of controls) {
  for (const button of buttons) button.addEventListener("click", () => {
   if (!values.includes(button.dataset[dataKey])) return;
   setter(button.dataset[dataKey]); saved();
  });
 }
 trigger.addEventListener("click", () => {
  if (dialog.open || document.querySelector("dialog[open]") || ["confirm-modal","inspect-modal","more-sheet"].some(id => !$(id)?.hidden)) return;
  sync(); if (status) status.textContent = "Saved on this browser";
  dialog.showModal(); trigger.setAttribute("aria-expanded","true");
  $("display-close")?.focus();
 });
 $("display-close")?.addEventListener("click", () => dialog.close());
 $("display-reset")?.addEventListener("click", () => {
  setTheme("dark"); setDensity("comfortable"); setWorkspaceWidth("standard"); saved();
 });
 dialog.addEventListener("close", () => {
  trigger.setAttribute("aria-expanded","false"); trigger.focus({preventScroll:true});
 });
}

function studio(title) {
 const opener = document.activeElement;
 const dialog = el("dialog", "studio");
 dialog.setAttribute("aria-label", title);
 const head = el("div", "card-label");
 head.append(el("strong", "", title), btn("Close", () => dialog.close(), "btn sm ghost"));
 dialog.append(head);
 document.body.append(dialog);
 dialog.addEventListener("close", () => {
  if (dialog.contains($("confirm-modal"))) closeModal(false);
  if (dialog.contains($("inspect-modal"))) closeInspect();
  dialog.remove();
  restoreFocus(opener);
 });
 dialog.showModal();
 return dialog;
}
// Preview a local export of direct media files. No remote profile fetching,
// page discovery, extractor probing, or queue mutation is performed here.
function choices(options, value) {
 const select = el("select");
 for (const [key, label] of options) select.add(new Option(label, key));
 select.value = value ?? "";
 return select;
}
function field(label, input) {
 const box = el("label", "field");
 box.append(el("span", "kpi-meta", label), input);
 return box;
}

function setMoreTrigger(node) {
 moreTrigger = node;
}

function initUI() {
 $("modal-cancel").addEventListener("click", () => closeModal(false));
 $("modal-confirm").addEventListener("click", () => closeModal(true));
 $("confirm-modal").addEventListener("click", (e) => { if (e.target === $("confirm-modal")) closeModal(false); });
 $("inspect-close").addEventListener("click", closeInspect);
 $("inspect-modal").addEventListener("click", (e) => { if (e.target === $("inspect-modal")) closeInspect(); });
 document.addEventListener("keydown", (e) => {
  const confirm = $("confirm-modal"), inspect = $("inspect-modal");
  const dialogs = document.querySelectorAll("dialog[open]");
  const nativeDialog = dialogs[dialogs.length - 1];
  if (!confirm.hidden) trapOverlayFocus(e, confirm);
  else if (!inspect.hidden) trapOverlayFocus(e, inspect);
  else if (nativeDialog) trapOverlayFocus(e, nativeDialog);
  else trapMoreFocus(e);
  if (e.key === "Escape" && !e.defaultPrevented) {
   if (!confirm.hidden) { e.preventDefault(); closeModal(false); }
   else if (!inspect.hidden) { e.preventDefault(); closeInspect(); }
   else if (!nativeDialog && !$("more-sheet").hidden) { e.preventDefault(); setMoreOpen(false); }
  }
 });
 try {
  savedTheme = localStorage.getItem("enc_theme") || "dark";
  if (localStorage.getItem("enc_telegram_theme_manual") === "1") document.documentElement.dataset.telegramTheme = "manual";
 } catch (_) {}
 setTheme(savedTheme, "initial");
 initDisplayPreferences();
 $("theme-toggle").addEventListener("click", flipTheme);
 $("mb-theme-toggle").addEventListener("click", flipTheme);
}

export { NS, $, el, svg, btn, makeTable, kpiCard, ICONS, STROKE_ICONS, icon, ramUsagePct, diskDisplayMetrics, fmtBytes, fmtDur, fmtTime, fmtNum, titleCase, tone, safePct, toast, modalRes, prevFocus, closeModal, confirmDialog, inspectController, closeInspect, moreTrigger, setMoreOpen, trapMoreFocus, openInspectModal, setTheme, savedTheme, flipTheme, studio, choices, field, setMoreTrigger, initUI };
