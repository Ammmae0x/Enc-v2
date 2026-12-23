"use strict";
(() => {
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
  settings: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zm8.9 4a7 7 0 0 0-.1-1.2l2-1.5-2-3.5-2.4 1a7.4 7.4 0 0 0-2-1.2L16 3h-4l-.4 2.6a7.4 7.4 0 0 0-2 1.2l-2.4-1-2 3.5 2 1.5a7 7 0 0 0 0 2.4l-2 1.5 2 3.5 2.4-1a7.4 7.4 0 0 0 2 1.2L12 21h4l.4-2.6a7.4 7.4 0 0 0 2-1.2l2.4 1 2-3.5-2-1.5c.1-.4.1-.8.1-1.2z",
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
 const fmtBytes = (b) => {
  if (b == null || !Number.isFinite(Number(b))) return "—";
  const neg = b < 0;
  let v = Math.abs(Number(b)), i = 0;
  const u = ["B", "KB", "MB", "GB", "TB"];
  while (v >= 1000 && i < u.length - 1) { v /= 1000; i++; }
  return (neg ? "-" : "") + v.toFixed(i === 0 ? 0 : v >= 100 ? 1 : 2) + " " + u[i];
 };
 const fmtDur = (sec) => {
  if (sec == null || !Number.isFinite(Number(sec)) || Number(sec) < 0) return "—";
  const t = Math.round(Number(sec)), h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = t % 60;
  const p = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${p(h)}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
 };
 const fmtTime = (v) => {
  if (v == null || v === "") return "—";
  const num = typeof v === "number" ? v : (typeof v === "string" && /^\d+(?:\.\d+)?$/.test(v.trim()) ? Number(v.trim()) : NaN);
  const d = Number.isFinite(num) ? new Date(num * 1000) : new Date(v);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
 };
 const fmtNum = (v, suf = "", dig = 2) => (v == null || !Number.isFinite(Number(v)) ? "—" : Number(v).toFixed(dig) + suf);
 const titleCase = (s) => String(s || "").replaceAll("_", " ").replace(/\b\w/g, (c) => c.toUpperCase());
 const tone = (pct) => (pct >= 88 ? "tone-crit" : pct >= 75 ? "tone-warn" : "tone-ok");
 const safePct = (pct) => { const n = Number(pct); return Number.isFinite(n) ? Math.max(0, Math.min(100, n)) : 0; };
 // Pure SVG Charts & Gauges
 const svgGauge = (pct) => {
  const val = safePct(pct), r = 24, c = 2 * Math.PI * r;
  const s = svg("svg", { viewBox: "0 0 64 64", class: "gauge-svg", role: "img", "aria-label": `${val.toFixed(1)}%` });
  s.append(
   svg("circle", { cx: 32, cy: 32, r, class: "gauge-track" }),
   svg("circle", { cx: 32, cy: 32, r, class: "gauge-arc " + tone(val), "stroke-dasharray": c.toFixed(2), "stroke-dashoffset": (c * (1 - val / 100)).toFixed(2) })
  );
  const tx = svg("text", { x: 32, y: 32, class: "gauge-txt num" });
  tx.textContent = Math.round(val) + "%";
  s.append(tx);
  return s;
 };
 const svgSpark = (vals, cur) => {
  const s = svg("svg", { viewBox: "0 0 200 34", preserveAspectRatio: "none", class: "spark-svg", "aria-hidden": "true" });
  const cleanCur = Number.isFinite(Number(cur)) ? Number(cur) : 0;
  const cleanVals = (Array.isArray(vals) ? vals : []).map(Number).filter(Number.isFinite);
  const pts = cleanVals.length >= 2 ? cleanVals : [cleanCur, cleanCur];
  const maxV = Math.max(100, ...pts), minV = Math.min(0, ...pts), span = Math.max(1, maxV - minV);
  const step = 200 / Math.max(1, pts.length - 1);
  const coords = pts.map((v, i) => `${(i * step).toFixed(1)},${(31 - ((v - minV) / span) * 27).toFixed(1)}`);
  const tn = tone(cleanCur);
  s.append(
   svg("polygon", { class: "spark-area " + tn, points: `0,33 ${coords.join(" ")} 200,33` }),
   svg("polyline", { class: "spark-line " + tn, points: coords.join(" ") })
  );
  return s;
 };
 const svgBar = (pct, active) => {
  const w = safePct(pct);
  const s = svg("svg", { viewBox: "0 0 100 9", preserveAspectRatio: "none", class: "stage-pbar", role: "progressbar", "aria-valuenow": w, "aria-valuemin": 0, "aria-valuemax": 100 });
  s.append(
   svg("rect", { x: 0, y: 0, width: 100, height: 9, rx: .9, ry: 4.5, class: "pbar-bg" }),
   svg("rect", { x: 0, y: 0, width: w.toFixed(1), height: 9, rx: .9, ry: 4.5, class: active ? "pbar-fill active" : "pbar-fill" })
  );
  return s;
 };
 // Visual interpolation is bounded by the most recent confirmed percent.
 // The token is the attempt/transfer generation, never a filename. Unknown
 // identities, regressions, paused transfers and reduced motion snap to truth.
 const PROGRESS_MOTION = new Map();
 const stopProgressMotion = slot => {
  const old = PROGRESS_MOTION.get(slot);
  if (old?.frame != null) cancelAnimationFrame(old.frame);
  PROGRESS_MOTION.delete(slot);
 };
 const clearProgressMotion = () => {
  for (const slot of PROGRESS_MOTION.keys()) stopProgressMotion(slot);
 };
 const paintConfirmedProgress = (slot, identity, pct, active, bar, labels = [], rect = null, estimated = false) => {
  if (pct == null || !Number.isFinite(Number(pct))) { stopProgressMotion(slot); return; }
  const target = safePct(pct), fill = rect || bar.querySelector(".pbar-fill");
  bar.classList.add("smooth-pbar");
  // Assistive technology gets the confirmed number, not the visual tween.
  bar.setAttribute("aria-valuenow", String(target));
  if (estimated) bar.setAttribute("aria-valuetext", `Estimated ${target.toFixed(1)} percent`);
  else bar.removeAttribute("aria-valuetext");
  const paint = (state, value) => {
   state.shown = Math.min(state.target, Math.max(0, value));
   const rounded = state.shown.toFixed(1);
   if (state.fill && state.fill.getAttribute("width") !== rounded) state.fill.setAttribute("width", rounded);
   const text = (state.estimated ? "≈" : "") + rounded + "%";
   for (const node of state.labels) if (node && node.textContent !== text) node.textContent = text;
  };
  const old = PROGRESS_MOTION.get(slot);
  const same = Boolean(identity && old?.identity === identity);
  const motion = same && active && old.active && target >= old.target &&
   !document.hidden && !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches &&
   typeof requestAnimationFrame === "function";
  if (motion && target === old.target && old.frame != null) {
   // SSE may rebuild Overview while a previous tween is still running.
   // Transfer the existing animation to the replacement elements.
   old.fill = fill; old.labels = labels; old.bar = bar;
   paint(old, old.shown);
   return;
  }
  const from = motion && target > old.shown ? old.shown : target;
  stopProgressMotion(slot);
  const state = { identity, target, shown: from, active, fill, labels, bar, estimated, frame: null };
  if (identity) PROGRESS_MOTION.set(slot, state);
  paint(state, from);
  if (!identity || from >= target) return;
  // Short enough to remain useful even when snapshots arrive rapidly.
  // No speed-based extrapolation, future guesses or percentage creep.
  const duration = target === 100 ? 650 : 1400, began = performance.now();
  const step = now => {
   if (PROGRESS_MOTION.get(slot) !== state) return;
   if (document.hidden || !state.bar.isConnected || window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
    paint(state, state.target); state.frame = null; return;
   }
   const fraction = Math.max(0, Math.min(1, (now - began) / duration));
   const eased = 1 - (1 - fraction) ** 2;
   paint(state, from + (target - from) * eased);
   state.frame = fraction < 1 ? requestAnimationFrame(step) : null;
  };
  state.frame = requestAnimationFrame(step);
 };
 const progressIdentity = stage => {
  if (!stage) return null;
  if (stage.preview_id) return "encode:" + stage.preview_id;
  if (stage.progress_token) return "transfer:" + stage.progress_token + (stage.total_bytes != null ? (stage.progress_estimated ? ":estimate:" : ":total:") + stage.total_bytes : "");
  return null;
 };
 const svgDailyChart = (daily) => {
  const wrap = el("div", "chart-wrap");
  const rows = Array.isArray(daily) && daily.length ? daily : [];
  if (!rows.length) { wrap.append(el("div", "empty-state", "No daily compression data yet.")); return wrap; }
  const W = 560, H = 168, top = 20, bot = 138, plotH = bot - top;
  const values = rows.map(d => { const n = Number(d?.saved_gb); return Number.isFinite(n) ? n : 0; });
  const maxGB = Math.max(0.1, ...values), minGB = Math.min(0, ...values), span = maxGB - minGB;
  const zeroY = top + (maxGB / span) * plotH;
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart-svg", role: "img", "aria-label": "14-day net savings in GB; negative values mean output grew" });
  for (let g = 0; g <= 3; g++) s.append(svg("line", { x1: 8, y1: (top + (plotH * g) / 3).toFixed(1), x2: W - 8, y2: (top + (plotH * g) / 3).toFixed(1), class: "chart-grid" }));
  s.append(svg("line", { x1: 8, y1: zeroY.toFixed(1), x2: W - 8, y2: zeroY.toFixed(1), class: "chart-zero" }));
  const slotW = (W - 20) / rows.length, barW = Math.max(10, slotW - 10);
  rows.forEach((d, i) => {
   const gb = values[i], available = gb < 0 ? bot - zeroY : zeroY - top;
   const bh = gb !== 0 ? Math.min(available, Math.max(4, (Math.abs(gb) / span) * plotH)) : 3;
   const x = 10 + i * slotW + (slotW - barW) / 2;
   const y = gb < 0 ? zeroY : gb > 0 ? zeroY - bh : Math.max(top, Math.min(bot - bh, zeroY - bh / 2));
   const rect = svg("rect", { x: x.toFixed(1), y: y.toFixed(1), width: barW.toFixed(1), height: bh.toFixed(1), rx: 4, class: gb > 0 ? "chart-bar" : gb < 0 ? "chart-bar negative" : "chart-bar empty" });
   const tip = svg("title");
   const detail = gb < 0 ? `${gb.toFixed(2)} GB net savings (output grew)` : `${gb.toFixed(2)} GB saved`;
   tip.textContent = `${d?.date || ""}: ${detail} (${d?.jobs || 0} job${d?.jobs === 1 ? "" : "s"})`;
   rect.append(tip);
   s.append(rect);
   if (gb !== 0) {
    const vt = svg("text", { x: (x + barW / 2).toFixed(1), y: (gb < 0 ? y + bh + 11 : y - 5).toFixed(1), class: "chart-val num" });
    vt.textContent = Math.abs(gb) >= 10 ? gb.toFixed(0) : gb.toFixed(1);
    s.append(vt);
   }
   if (i % 2 === 0 || i === rows.length - 1) {
    const lt = svg("text", { x: (x + barW / 2).toFixed(1), y: H - 10, class: "chart-lbl num" });
    lt.textContent = String(d?.date || "").slice(5);
    s.append(lt);
   }
  });
  wrap.append(s);
  return wrap;
 };
 // Toasts & Confirmation Modal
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
 let modalRes = null, prevFocus = null;
 const closeModal = (val) => {
  $("confirm-modal").hidden = true;
  if (prevFocus && prevFocus.focus) prevFocus.focus();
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
  $("confirm-modal").hidden = false;
  c.focus();
  return new Promise((r) => { modalRes = r; });
 };
 $("modal-cancel").addEventListener("click", () => closeModal(false));
 $("modal-confirm").addEventListener("click", () => closeModal(true));
 $("confirm-modal").addEventListener("click", (e) => { if (e.target === $("confirm-modal")) closeModal(false); });
 let inspectController;
 const closeInspect = () => {
  inspectController?.abort();
  $("inspect-modal").hidden = true;
 };
 $("inspect-close").addEventListener("click", closeInspect);
 $("inspect-modal").addEventListener("click", (e) => { if (e.target === $("inspect-modal")) closeInspect(); });
 // The mobile More sheet is a modal navigation surface. Keep its focus
 // inside the sheet and restore the opener after any dismissal.
 let moreTrigger = null;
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
  if (sheet.hidden || !$("confirm-modal").hidden || !$("inspect-modal").hidden || e.key !== "Tab") return;
  const buttons = [...sheet.querySelectorAll("button:not(:disabled)")];
  if (!buttons.length) return;
  const index = buttons.indexOf(document.activeElement);
  if (index < 0 || (e.shiftKey ? index === 0 : index === buttons.length - 1)) {
   e.preventDefault();
   buttons[e.shiftKey ? buttons.length - 1 : 0].focus();
  }
 };
 document.addEventListener("keydown", (e) => {
  trapMoreFocus(e);
  if (e.key === "Escape") {
   if (!$("confirm-modal").hidden) closeModal(false);
   if (!$("inspect-modal").hidden) closeInspect();
   if (!$("more-sheet").hidden) setMoreOpen(false);
  }
 });
 async function openInspectModal(jobId) {
  inspectController?.abort();
  const ctrl = inspectController = new AbortController();
  $("inspect-title").textContent = "Inspecting media…";
  $("inspect-body").replaceChildren(el("div", "kpi-meta", "Loading probe metadata…"));
  $("inspect-modal").hidden = false;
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
 const setTheme = (t) => {
  const v = t === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = v;
  $("theme-toggle").textContent = v === "light" ? "Dark" : "Light";
  $("mb-theme-toggle").textContent = v === "light" ? "Dark" : "Light";
  try { localStorage.setItem("enc_theme", v); } catch (_) {}
 };
 let savedTheme = "dark";
 try { savedTheme = localStorage.getItem("enc_theme") || "dark"; } catch (_) {}
 setTheme(savedTheme);
 const flipTheme = () => setTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
 $("theme-toggle").addEventListener("click", flipTheme);
 $("mb-theme-toggle").addEventListener("click", flipTheme);
 // Views & Setting Categories
 const VIEWS = [
  { id: "overview", label: "Overview", sub: "Live container telemetry & pipeline control", p: 1 },
  { id: "live", label: "Live Preview", mb: "Live", sub: "Real-time encode frame preview & telemetry", p: 1 },
  { id: "queue", label: "Queue", sub: "Reorder, assign presets, or clear idle jobs", p: 1 },
  { id: "presets", label: "Presets", sub: "FFmpeg preset studio & performance benchmarks", p: 0 },
  { id: "autorules", label: "Autorules", sub: "Declarative matcher-to-action routing rules", p: 0 },
  { id: "rss", label: "RSS", sub: "Subscribe, filter, pause, or poll RSS feeds", p: 0 },
  { id: "history", label: "Analytics", sub: "Compression metrics, daily trends & encode history", p: 1 },
  { id: "quarantine", label: "Quarantine", sub: "Held failed jobs ready for replay or cleanup", p: 0 },
  { id: "ops", label: "Operations", sub: "Error ring logs, portable backups & safe cleanup", p: 0 },
  { id: "settings", label: "Settings", sub: "Profiles & categorized runtime configuration", p: 1 },
 ];
 const GROUPS = [
  { id: "general", label: "General & Profiles", keys: ["quiet_mode", "content_classifier_mode", "classifier_visual_probe", "nsfw_visual_mode", "anomaly_alerts_enabled", "smart_frame_avoid_black"] },
  { id: "video", label: "Video & Encoding", keys: ["hd_video_cover", "hd_photo_mode", "chapter_skip_frames", "anilist_video_cover", "quality_guard_enabled", "min_ssim_threshold", "visual_restore", "smart_audio_mode", "smart_remux", "bloat_guard", "hw_sw_fallback", "auto_crop", "oom_codec_fallback", "smart_fps_cap", "smart_fps_max", "auto_rotation_fix", "preserve_color_tags", "stream_faststart_gop", "auto_deinterlace", "auto_edge_trim", "edge_trim_max_pct", "smart_low_bitrate_bypass", "low_bitrate_codecs", "low_bitrate_480p_kbps", "low_bitrate_720p_kbps", "low_bitrate_1080p_kbps", "low_bitrate_4k_kbps", "subtitle_hygiene", "audio_lang_filter", "subtitle_lang_filter", "sample_crf_tuner", "sample_crf_profile", "sample_crf_min_duration", "sample_crf_min_delta", "sample_crf_max_delta", "sampling_min_free_ram_mb", "auto_quality_check", "quality_ssim_threshold", "auto_quality_retry", "quality_retry_crf_step", "quality_min_crf", "quality_max_retries", "post_encode_sanity_gate", "sanity_duration_tol_pct"] },
  { id: "queue", label: "Queue & Automation", keys: ["queue_dedup_enabled", "queue_dedup_scope", "queue_dedup_size_tol_pct", "queue_dedup_dur_tol_sec", "series_grouping_enabled", "quick_wins_first", "quick_wins_max_mb", "quick_wins_fairness_streak", "day_night_size_split", "day_night_heavy_mb", "quarantine_max_failures", "ytdlp_default_quality", "ytdlp_concurrent_fragments", "ytdlp_max_playlist_items"] },
  { id: "previews", label: "Media Previews", keys: ["screenshot_source", "auto_sheet", "contact_sheet_source", "auto_sample"] },
  { id: "privacy", label: "Dashboard Privacy", keys: ["dashboard_hide_filenames", "dashboard_hide_nsfw_badges"] },
  { id: "notify", label: "Notifications & Diff", keys: ["auto_visual_diff", "visual_diff_delivery", "visual_diff_log_channel", "visual_diff_spoiler", "visual_diff_frames", "visual_diff_hd"] },
  { id: "maintenance", label: "Maintenance & Backups", keys: ["prefetch_max_ram_pct", "auto_backup_enabled", "auto_backup_interval_hours", "orphan_cleanup_interval_hours"] },
 ];
 const PREVIEW_SOURCE_SETTINGS = {
  screenshot_source: "Screenshots Source",
  contact_sheet_source: "Contact Sheet Source",
 };
 const PREVIEW_SOURCE_OPTIONS = {
  original: "Original video (before encoding)",
  encoded: "Encoded output (after encoding)",
 };
 const S = {
  view: "overview", seq: 0, timer: null, pollMs: 5000, liveIntervalMs: 5000, backoffMs: 5000, sseBackoffMs: 5000, refreshCtrl: null, ramRing: [],
  es: null, sseLive: false, sseOverviewAt: null, sseOverviewVersion: 0, sseLogsVersion: 0, opsPollCtrl: null, sseRetryTimer: null, sseErrs: 0, liveLogs: [], opsLevel: "ALL", opsAutoScroll: true, opsLogDraw: null,
  queueSnapshotToken: null, qPageSize: "auto", qPage: 1, qSearch: "", qStage: "all", qAddOpen: false, qAddBusy: false, qLayout: "auto", qDraft: { url: "", preset: "", rename: "" }, rssAddOpen: false, rssAddBusy: false, rssDraft: {}, rssRunning: false, preEdit: null, preForm: false, preBusy: false, opsSearch: "",
  hist: { page: 1, q: "", searchDraft: "", preset: "", codec: "", category: "", sort: "newest" },
  setCat: "general", setSearch: "", pending: {}, settingsBusy: false,
 };
 try {
  const qLayout = localStorage.getItem("enc_queue_layout");
  if (["auto", "cards", "table"].includes(qLayout)) S.qLayout = qLayout;
  const qPageSize = localStorage.getItem("enc_queue_page_size");
  if (["auto", "100", "250", "all"].includes(qPageSize)) S.qPageSize = qPageSize;
  const sp = localStorage.getItem("enc_poll_ms");
  if (["0", "3000", "5000", "15000"].includes(sp)) S.pollMs = Number(sp);
  const lp = localStorage.getItem("enc_live_interval_ms");
  if (["0", "3000", "5000", "10000"].includes(lp)) S.liveIntervalMs = Number(lp);
 } catch (_) {}
 // Dashboard-only display preferences. Do not modify API requests, media,
 // worker settings, detection results or Telegram captions.
 const DASHBOARD_PRIVACY_SETTINGS = {
  dashboard_hide_filenames: ["Hide filenames", "Hide displayed media filenames and log/error details that could contain them. This browser only; downloads and exports are unchanged."],
  dashboard_hide_nsfw_badges: ["Hide NSFW badges", "Hide NSFW badges and scan results in this dashboard. Detection and Telegram labels stay unchanged."],
 };
 const DASHBOARD_PRIVACY = {dashboard_hide_filenames:false, dashboard_hide_nsfw_badges:false};
 function readDashboardPrivacy() {
  for (const key of Object.keys(DASHBOARD_PRIVACY)) {
   try { DASHBOARD_PRIVACY[key] = localStorage.getItem("enc_" + key) === "1"; } catch (_) {}
  }
 }
 function setDashboardPrivacy(key, value) {
  if (!Object.prototype.hasOwnProperty.call(DASHBOARD_PRIVACY, key)) return;
  DASHBOARD_PRIVACY[key] = Boolean(value);
  // A preserved Add Job draft may contain a result from before the toggle.
  S.qDraft?.probe?.controller?.abort();
  if (S.qDraft) S.qDraft.probe = null;
  try { localStorage.setItem("enc_" + key, value ? "1" : "0"); } catch (_) {}
 }
 function dashboardPrivacyText(value, hideNames, hideNsfw) {
  if (typeof value !== "string" || !value) return value;
  if (hideNames) return "Details hidden";
  return hideNsfw ? value.replace(/🔞\s*/g, "").replace(/nsfw/gi, "content") : value;
 }
 function dashboardPrivacyProjection(path, data, privacy = DASHBOARD_PRIVACY) {
  const hideNames = Boolean(privacy.dashboard_hide_filenames), hideNsfw = Boolean(privacy.dashboard_hide_nsfw_badges);
  if (!data || typeof data !== "object" || (!hideNames && !hideNsfw)) return data;
  const endpoint = path.split("?")[0];
  const masked = value => (hideNames && typeof value === "string" && value ? "File name hidden" : value);
  const media = (item, queue = false) => {
   if (!item || typeof item !== "object") return item;
   const result = {...item};
   if (hideNames) {
    if (queue && item.name) result._search_name = item.name;
    if ("name" in item) result.name = masked(item.name);
    if ("display_name" in item) result.display_name = masked(item.display_name);
   }
   if (hideNsfw) {
    if (item.category === "nsfw") {
     if (queue) result._search_category = item.category;
     result.category = null;
    }
    if ("nsfw_scan" in item) result.nsfw_scan = null;
   }
   return result;
  };
  if (endpoint === "/api/overview") {
   const stages = {};
   for (const [key, stage] of Object.entries(data.stages || {})) stages[key] = media(stage);
   return {...data, active_job:media(data.active_job), stages,
    ...(hideNsfw && data.active_category === "nsfw" ? {active_category:null} : {}),
    ...(hideNsfw && data.preflight?.kind === "nsfw_visual"
     ? {preflight:{kind:"visual_scan",samples:data.preflight.samples}} : {})};
  }
  if (endpoint === "/api/queue" || endpoint === "/api/history") {
   return {...data, items:(data.items || []).map(item => media(item, endpoint === "/api/queue"))};
  }
  if (endpoint === "/api/queue/inspect" || endpoint === "/api/queue/probe_url") {
   const result = media(data);
   if (data.inspection && hideNsfw) {
    const cls = data.inspection.classification;
    const rec = data.inspection.recommendation;
    result.inspection = {...data.inspection,
     ...(cls?.category === "nsfw" ? {classification:{...cls,category:null}} : {}),
     ...(rec && typeof rec === "object" ? {recommendation:{...rec,reason:dashboardPrivacyText(rec.reason,false,true),summary:dashboardPrivacyText(rec.summary,false,true)}} : {})};
   }
   return result;
  }
  if (endpoint === "/api/queue/enqueue") return media(data);
  if (endpoint === "/api/quarantine") return {...data, items:(data.items || []).map(item => ({
   ...media(item), error_message:dashboardPrivacyText(item.error_message, hideNames, hideNsfw)
  }))};
  if (endpoint === "/api/rss" && hideNames) return {...data, items:(data.items || []).map(item => ({...item,last_title:masked(item.last_title)}))};
  return data;
 }
 readDashboardPrivacy();
 // HTTP Client
 async function req(path, body, signal) {
  const opts = body instanceof FormData ? { method: "POST", headers: { "X-Enc-Dashboard": "1" }, body } : body ? { method: "POST", headers: { "Content-Type": "application/json", "X-Enc-Dashboard": "1" }, body: JSON.stringify(body) } : {};
  if (signal) opts.signal = signal;
  const res = await fetch(path, opts);
  if (res.status === 401) { location.replace("/login"); throw new Error("Session expired"); }
  let data = null;
  try { data = await res.json(); } catch (_) {}
  if (!res.ok) {
   const fallback = res.status === 409 ? "State changed. Refreshed — retry." : `Request failed (${res.status})`;
   const detail = data?.error;
   const message = DASHBOARD_PRIVACY.dashboard_hide_filenames && detail
    ? fallback + " (details hidden)"
    : dashboardPrivacyText(detail, false, DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges) || fallback;
   throw Object.assign(new Error(message), { status: res.status });
  }
  return dashboardPrivacyProjection(path, data);
 }
 async function reqSnapshot(path, signal) {
  // Background dashboard reads must not lose their polling cadence to a
  // stalled mobile/network request. Keep mutation and other action requests unchanged.
  const aborted = () => Object.assign(new Error("Snapshot interrupted"), { name: "AbortError" });
  if (signal?.aborted) throw aborted();
  const local = new AbortController();
  let timedOut = false, onAbort;
  const stopped = new Promise((_, reject) => {
   onAbort = () => reject(aborted());
   local.signal.addEventListener("abort", onAbort, { once: true });
  });
  const relayAbort = () => local.abort();
  signal?.addEventListener("abort", relayAbort, { once: true });
  const deadline = setTimeout(() => { timedOut = true; local.abort(); }, 20000);
  try {
   return await Promise.race([req(path, undefined, local.signal), stopped]);
  } catch (error) {
   if (timedOut) throw new Error("Dashboard update timed out");
   throw error;
  } finally {
   clearTimeout(deadline);
   local.signal.removeEventListener("abort", onAbort);
   signal?.removeEventListener("abort", relayAbort);
  }
 }
 async function mutate(path, body = {}, msg = null) {
  const res = await req(path, body);
  if (msg) toast(msg, "ok");
  await refresh();
  return res;
 }
 // Chrome & Nav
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
  const lbl = ov.draining ? "Draining" : ov.paused ? "Paused" : "Running";
  const cls = ov.draining || ov.paused ? "warn" : "ok";
  setP($("sb-state-pill"), $("sb-state-text"), lbl, cls);
  setP($("mb-state-pill"), $("mb-state-text"), lbl, cls);
  $("sb-live").textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const ram = Number(ov.memory?.pct || 0);
  const dsk = Number(ov.disk?.pct ?? (ov.disk?.limit_bytes ? (100 * ov.disk.used_bytes) / ov.disk.limit_bytes : 0));
  const dFree = ov.disk?.free_bytes ?? Math.max(0, (ov.disk?.limit_bytes || 0) - (ov.disk?.used_bytes || 0));
  $("mini-ram-txt").textContent = `${ram.toFixed(0)}% · ${fmtBytes(ov.memory?.used_bytes)}`;
  $("mini-ram-bar").value = ram;
  $("mini-ram-bar").className = "mini-bar " + tone(ram);
  $("mini-disk-txt").textContent = `${dsk.toFixed(0)}% · ${fmtBytes(dFree)} free`;
  $("mini-disk-bar").value = dsk;
  $("mini-disk-bar").className = "mini-bar " + tone(dsk);
  $("sheet-meters").replaceChildren(el("span", "num", `RAM ${ram.toFixed(0)}%`), el("span", "num", `Disk ${dsk.toFixed(0)}%`));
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
   if (S.view === "history") stopHistoryThumbWork();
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
 (() => {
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
  moreTrigger = more;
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
 })();
 function studio(title) {
  const dialog = el("dialog", "studio");
  const head = el("div", "card-label");
  head.append(el("strong", "", title), btn("Close", () => dialog.close(), "btn sm ghost"));
  dialog.append(head);
  document.body.append(dialog);
  dialog.addEventListener("close", () => dialog.remove());
  dialog.showModal();
  return dialog;
 }
 // Preview a local export of direct media files. No remote profile fetching,
 // page discovery, extractor probing, or queue mutation is performed here.
 function parseExportedMediaList(text) {
  const entries = [], seen = new Set();
  let invalid = 0, duplicates = 0;
  if (text.length > 65536) throw new Error("Media list is too large (maximum 65,536 characters).");
  for (const raw of text.split(/\r?\n/)) {
   const line = raw.trim();
   if (!line || line.startsWith("#")) continue;
   let url;
   try { url = new URL(line); } catch (_) { invalid++; continue; }
   if (!["https:", "http:"].includes(url.protocol) || url.username || url.password ||
    !/\.(mp4|mkv|webm|m4v|mov|avi)$/i.test(url.pathname)) { invalid++; continue; }
   url.hash = "";
   if (seen.has(url.href)) { duplicates++; continue; }
   if (entries.length >= 200) throw new Error("Preview at most 200 direct video files at a time.");
   seen.add(url.href);
   let name = url.pathname.split("/").at(-1);
   try { name = decodeURIComponent(name); } catch (_) {}
   entries.push({url:url.href,name});
  }
  return {entries,invalid,duplicates};
 }
 function previewExportedMediaList(onPrepare) {
  const dialog = studio("Preview exported media list");
  const info = el("p", "kpi-meta", "Paste or open a text/M3U export of direct video-file URLs you own or are allowed to download. Profile pages and streaming manifests are not fetched. Previewing and selecting items sends no network requests.");
  const file = el("input"); file.type = "file"; file.accept = ".txt,.m3u"; file.setAttribute("aria-label", "Open exported media list");
  const source = el("textarea"); source.placeholder = "https://media.example.com/clip.mp4"; source.setAttribute("aria-label", "Exported direct media URLs");
  const summary = el("p", "kpi-meta"); summary.setAttribute("role", "status");
  const results = el("div", "card media-list-results"); results.hidden = true;
  const actions = el("div", "cell-actions");
  const output = el("textarea"); output.readOnly = true; output.setAttribute("aria-label", "Selected direct media URLs");
  const selection = el("details"); selection.append(el("summary", "", "Show selected links to copy"), output); selection.hidden = true;
  let entries = [], selected = new Set(), checks = [], generation = 0, reading = false;
  const update = () => {
   selectAll.disabled = reading || !entries.length || selected.size === entries.length;
   clearAll.disabled = reading || !selected.size;
   prepare.disabled = reading || selected.size !== 1;
   selection.hidden = reading || !selected.size;
   output.value = reading ? "" : entries.filter((_,i)=>selected.has(i)).map(e=>e.url).join("\n");
   count.textContent = `${selected.size} of ${entries.length} selected`;
   checks.forEach(c=>c.disabled=reading);
  };
  const selectAll = el("button", "btn sm", "Select all"); selectAll.type = "button";
  const clearAll = el("button", "btn sm", "Clear selection"); clearAll.type = "button";
  const count = el("span", "pill num");
  const prepare = el("button", "btn sm primary", "Prepare one job"); prepare.type = "button";
  selectAll.addEventListener("click", () => { if (reading) return; selected = new Set(entries.map((_,i)=>i)); checks.forEach(c=>c.checked=true); update(); });
  clearAll.addEventListener("click", () => { if (reading) return; selected.clear(); checks.forEach(c=>c.checked=false); update(); });
  prepare.addEventListener("click", () => {
   if (reading || selected.size !== 1) return;
   const entry = entries[[...selected][0]];
   if (entry && onPrepare(entry.url)) dialog.close();
  });
  actions.append(selectAll,clearAll,count,prepare);
  const render = (preserveSelection = false) => {
   // Editing the export (including adding another pasted section) retains
   // only choices whose exact direct-file URLs are still in the new list.
   const prior = preserveSelection ? new Set(entries.filter((_,i)=>selected.has(i)).map(e=>e.url)) : new Set();
   selected.clear(); checks = []; entries = []; results.replaceChildren(); results.hidden = true;
   try {
    const parsed = parseExportedMediaList(source.value);
    entries = parsed.entries;
    summary.textContent = `${entries.length} direct video file(s) · ${parsed.duplicates} duplicate(s) skipped · ${parsed.invalid} unsupported line(s)`;
    entries.forEach((entry,i) => {
     const label = el("label");
     const check = el("input"); check.type = "checkbox";
     if (prior.has(entry.url)) { check.checked = true; selected.add(i); }
     const name = DASHBOARD_PRIVACY.dashboard_hide_filenames ? `Video ${i+1}` : entry.name;
     label.append(check,el("span","",name));
     check.addEventListener("change", () => { if (reading) return; if(check.checked) selected.add(i); else selected.delete(i); update(); });
     checks.push(check); results.append(label);
    });
    results.hidden = !entries.length;
   } catch (e) { summary.textContent = e.message; }
   update();
  };
  source.addEventListener("input", () => { generation++; reading=false; render(true); });
  file.addEventListener("change", async () => {
   const revision=++generation, chosen=file.files?.[0];
   if (!chosen) { reading=false; render(true); return; }
   // Prevent preparing an item from the old file while a replacement file
   // is still being read. The source remains editable to supersede the read.
   reading=true; summary.textContent="Reading local export…"; update();
   try {
    if (chosen.size > 65536) throw new Error("Media list is too large (maximum 64 KiB).");
    const text=await chosen.text();
    if (revision !== generation || !dialog.open) return;
    reading=false; source.value=text; render();
   } catch(e) {
    if (revision===generation && dialog.open) {
     reading=false; summary.textContent=(e.message || "Could not read this export.") + " Previous preview unchanged."; update();
    }
   }
  });
  dialog.addEventListener("close", () => { generation++; });
  dialog.append(info,file,source,summary,actions,results,selection,
   el("p","kpi-meta","Prepare one job fills Add Job for your review. Nothing is enqueued until you explicitly press Enqueue URL."));
  render();
 }
 function downloadLink(id, label = "Download") {
  const link = el("a", "btn xs", label);
  link.href = "/api/media/stream/" + id + "?download=1";
  return link;
 }
 // Retain at most two pages of thumbnail DOM nodes. Background history
 // refreshes should not restart a failed image or an explicit pending retry.
 const HISTORY_THUMB_TILES = new Map();
 const HISTORY_THUMB_TILE_LIMIT = 100;
 // Optional Watch bookmarks are page-local, bounded, and scoped to the exact
 // History row and file variant. They never auto-seek on opening a player.
 const WATCH_POSITIONS = new Map();
 const WATCH_POSITION_LIMIT = 100;
 // Native lazy images can all request Telegram simultaneously within the
 // browser's preload margin. On a one-download container that turns a page
 // of thumbnails into a queue of timed-out requests ahead of the player.
 const HISTORY_THUMB_PENDING = new Map();
 const HISTORY_THUMB_ENTRIES = new WeakMap();
 let historyThumbObserver = null, activeHistoryThumb = null, historyWatchCount = 0;
 function pumpHistoryThumbs() {
  if (activeHistoryThumb || historyWatchCount) return;
  for (const [entry, explicit] of HISTORY_THUMB_PENDING) {
   HISTORY_THUMB_PENDING.delete(entry);
   if (entry.disposed || !entry.tile.isConnected) continue;
   if (entry.state !== "idle" && !explicit) continue;
   activeHistoryThumb = entry;
   entry.explicit = explicit;
   entry.state = "loading";
   entry.cover.loading = "eager";
   entry.timer = setTimeout(() => {
    if (activeHistoryThumb !== entry) return;
    entry.cover.removeAttribute("src");
    entry.cover.onerror();
   }, 40000);
   entry.cover.src = entry.url;
   break;
  }
 }
 function releaseHistoryThumb(entry) {
  clearTimeout(entry.timer);
  entry.timer = null;
  if (activeHistoryThumb === entry) activeHistoryThumb = null;
  pumpHistoryThumbs();
 }
 function observeHistoryThumb(entry) {
  if (typeof IntersectionObserver === "undefined" || entry.state !== "idle") return;
  if (!historyThumbObserver) {
   historyThumbObserver = new IntersectionObserver(changes => {
    for (const change of changes) {
     const entry = HISTORY_THUMB_ENTRIES.get(change.target);
     if (!entry || entry.disposed) continue;
     entry.inView = change.isIntersecting;
     if (entry.state !== "idle") continue;
     if (change.isIntersecting) {
      if (!HISTORY_THUMB_PENDING.has(entry)) HISTORY_THUMB_PENDING.set(entry, false);
     }
     else if (HISTORY_THUMB_PENDING.get(entry) !== true) HISTORY_THUMB_PENDING.delete(entry);
    }
    // A slow background thumbnail for rows the user has already scrolled
    // past must not delay the newly visible rows. Never interrupt an explicit
    // retry for scrolling, or cancel work when there is nothing else to load.
    if (activeHistoryThumb?.inView === false && !activeHistoryThumb.explicit &&
     [...HISTORY_THUMB_PENDING].some(([entry]) => !entry.disposed && entry.tile.isConnected && entry.state === "idle")) {
     interruptHistoryThumb(false);
    }
    pumpHistoryThumbs();
   }, {rootMargin:"120px 0px"});
  }
  HISTORY_THUMB_ENTRIES.set(entry.tile, entry);
  historyThumbObserver.observe(entry.tile);
 }
 function disposeHistoryThumb(entry) {
  if (!entry) return;
  entry.disposed = true;
  historyThumbObserver?.unobserve(entry.tile);
  HISTORY_THUMB_PENDING.delete(entry);
  if (activeHistoryThumb === entry) {
   entry.cover.removeAttribute("src");
   releaseHistoryThumb(entry);
  }
 }
 function interruptHistoryThumb(resume) {
  if (!activeHistoryThumb) return;
  const entry = activeHistoryThumb;
  clearTimeout(entry.timer);
  entry.timer = null;
  entry.state = "idle";
  activeHistoryThumb = null;
  entry.cover.removeAttribute("src");
  if (resume && entry.tile.isConnected) {
   const pending = [...HISTORY_THUMB_PENDING];
   HISTORY_THUMB_PENDING.clear();
   HISTORY_THUMB_PENDING.set(entry, Boolean(entry.explicit));
   for (const [other, explicit] of pending) if (other !== entry) HISTORY_THUMB_PENDING.set(other, explicit);
  }
 }
 function stopHistoryThumbWork() {
  HISTORY_THUMB_PENDING.clear();
  historyThumbObserver?.disconnect();
  historyThumbObserver = null;
  interruptHistoryThumb(false);
 }
 function pruneHistoryThumbTiles(items) {
  // Older history records can refer to the same media ID. Each displayed
  // occurrence needs its own DOM node/retry state, not another row's node.
  const seen = new Map();
  const keys = items.map(row => {
   const id = row.history_id;
   if (!id) return null;
   const occurrence = seen.get(id) || 0;
   seen.set(id, occurrence + 1);
   return occurrence ? `${id}#${occurrence}` : id;
  });
  // Do not keep detached old tables alive through cached child nodes.
  const visible = new Set(keys.filter(Boolean));
  const obsolete = [...HISTORY_THUMB_TILES.keys()].filter(key => !visible.has(key));
  for (const key of obsolete) HISTORY_THUMB_PENDING.delete(HISTORY_THUMB_TILES.get(key));
  for (const key of obsolete) { disposeHistoryThumb(HISTORY_THUMB_TILES.get(key)); HISTORY_THUMB_TILES.delete(key); }
  return keys;
 }
 function historyThumb(row, actions = null, cacheKey = row.history_id) {
  const key = actions && cacheKey;
  const cached = key && HISTORY_THUMB_TILES.get(key);
  if (cached) {
   cached.row = row;
   cached.tile.setAttribute("aria-label", `Watch ${row.name || "encoded video"}`);
   cached.retry.setAttribute("aria-label", `Retry preview for ${row.name || "encoded video"}`);
   actions.append(cached.retry);
   HISTORY_THUMB_TILES.delete(key);
   HISTORY_THUMB_TILES.set(key, cached);
   observeHistoryThumb(cached);
   return cached.tile;
  }
  const tile = el("button", "history-thumb-button");
  tile.type = "button";
  tile.setAttribute("aria-label", `Watch ${row.name || "encoded video"}`);
  const cover = el("img", "history-thumb");
  const fallback = el("span", "history-thumb-fallback", "Preview unavailable");
  const source = "/api/media/thumb/" + row.history_id;
  const retry = actions ? el("button", "btn xs", "Retry preview") : null;
  let attempt = 0;
  const entry = {row, tile, retry, cover, url:source, state:"idle", disposed:false, timer:null};
  if (retry) {
   retry.type = "button"; retry.hidden = true;
   retry.setAttribute("aria-label", `Retry preview for ${row.name || "encoded video"}`);
   retry.addEventListener("click", () => {
    if (retry.hidden || retry.disabled) return;
    retry.disabled = true;
    fallback.textContent = "Retrying preview…";
    // Explicit retries use the same single request queue, ahead of
    // background thumbnails. Older browsers retain native lazy loading.
    entry.url = `${source}?retry=${Date.now()}-${++attempt}`;
    if (typeof IntersectionObserver === "undefined") {
     cover.loading = "eager"; cover.src = entry.url;
    } else {
     entry.state = "idle";
     const pending = [...HISTORY_THUMB_PENDING];
     HISTORY_THUMB_PENDING.clear();
     HISTORY_THUMB_PENDING.set(entry, true);
     for (const [other, value] of pending) if (other !== entry) HISTORY_THUMB_PENDING.set(other, value);
     pumpHistoryThumbs();
    }
   });
   actions.append(retry);
  }
  fallback.hidden = true;
  cover.loading = "lazy"; cover.alt = "";
  cover.onerror = () => {
   if (entry.disposed || (typeof IntersectionObserver !== "undefined" && entry.state !== "loading")) return;
   entry.state = "failed";
   cover.hidden = true; fallback.hidden = false;
   fallback.textContent = "Preview unavailable";
   if (retry) { retry.hidden = false; retry.disabled = false; }
   releaseHistoryThumb(entry);
  };
  cover.onload = () => {
   if (entry.disposed || (typeof IntersectionObserver !== "undefined" && entry.state !== "loading")) return;
   entry.state = "loaded";
   cover.hidden = false; fallback.hidden = true;
   if (retry) { retry.hidden = true; retry.disabled = false; }
   releaseHistoryThumb(entry);
  };
  tile.append(cover, fallback);
  if (typeof IntersectionObserver === "undefined") cover.src = source;
  else {
   cover.hidden = true; fallback.hidden = false;
   fallback.textContent = "Loading preview…";
   observeHistoryThumb(entry);
  }
  tile.addEventListener("click", () => watch(entry.row));
  if (key) {
   HISTORY_THUMB_TILES.set(key, entry);
   while (HISTORY_THUMB_TILES.size > HISTORY_THUMB_TILE_LIMIT) {
    const oldest = HISTORY_THUMB_TILES.keys().next().value;
    disposeHistoryThumb(HISTORY_THUMB_TILES.get(oldest));
    HISTORY_THUMB_TILES.delete(oldest);
   }
  }
  return tile;
 }
 function watch(row) {
  const dialog = studio(row.name || "Playback");
  historyWatchCount++;
  interruptHistoryThumb(true);
  const video = el("video"), notice = el("div", "playback-error");
  const playbackStatus = el("div", "playback-status");
  const playbackBadge = el("span", "pill info"), playbackText = el("span", "kpi-meta");
  playbackStatus.setAttribute("role", "status");
  playbackStatus.append(playbackBadge, playbackText);
  const message = el("p"), actions = el("div", "cell-actions");
  const source = "/api/media/stream/" + row.history_id;
  let original = false;
  const sourceUrl = (useOriginal = original, alternate = false, download = false) => {
   const params = [];
   if (useOriginal) params.push("source=original");
   if (alternate) params.push("compatible=1");
   if (download) params.push("download=1");
   return source + (params.length ? "?" + params.join("&") : "");
  };
  let compatible = false, closed = false, diagnostic = null, resumeAt = null;
  let lastPlaybackTime = 0, diagnosed = false, resumeSeekFailed = false, playbackState = null;
  let positionTouched = false, metadataReady = false;
  const bookmarkKey = () => JSON.stringify([row.history_id, original]);
  const bookmarkLabel = sec => {
   const n = Math.floor(sec), h = Math.floor(n / 3600), m = Math.floor(n % 3600 / 60), s = n % 60;
   const p = v => String(v).padStart(2, "0");
   return (h ? p(h) + ":" : "") + p(m) + ":" + p(s);
  };
  const saveBookmark = () => {
   // An immediate close, or switching away while a file has only loaded
   // metadata, must not erase a previously captured playback position.
   if (!positionTouched || !row.history_id) return;
   const key = bookmarkKey(), position = resumeAt ?? lastPlaybackTime;
   WATCH_POSITIONS.delete(key);
   if (!video.ended && Number.isFinite(position) && position >= 2) {
    WATCH_POSITIONS.set(key, position);
    while (WATCH_POSITIONS.size > WATCH_POSITION_LIMIT) WATCH_POSITIONS.delete(WATCH_POSITIONS.keys().next().value);
   }
  };
  const refreshBookmark = () => {
   const previous = WATCH_POSITIONS.get(bookmarkKey());
   resumeBookmark.hidden = positionTouched || !Number.isFinite(previous);
   resumeBookmark.disabled = !metadataReady || diagnosed || !Number.isFinite(video.duration) || video.duration <= 0;
   if (!resumeBookmark.hidden) resumeBookmark.textContent = "Resume @ " + bookmarkLabel(previous);
  };
  const showPlaybackState = (state, label, detail, tone) => {
   if (closed || (diagnosed && state !== "error") || playbackState === state) return;
   playbackState = state;
   playbackStatus.hidden = state === "error";
   playbackBadge.className = "pill " + tone;
   playbackBadge.textContent = label;
   playbackText.textContent = detail;
  };
  const loadingPlayback = () => showPlaybackState("loading", "Loading", "Reading video information…", "info");
  const seekingPlayback = () => showPlaybackState("seek", "Seeking", "Loading the requested position…", "info");
  const waitingPlayback = () => {
   if (video.seeking) seekingPlayback();
   else if (video.readyState === 0) loadingPlayback();
   else showPlaybackState("buffer", "Buffering", "Waiting for video data. Retry if this persists.", "warn");
  };
  const readyPlayback = () => {
   if (video.seeking) seekingPlayback();
   else if (video.ended) showPlaybackState("ended", "Finished", "Playback completed.", "ok");
   // preload=metadata can deliberately stop before a decoded picture is ready.
   // A paused player with metadata is ready for the user's choice, not stalled.
   else if (video.paused && video.readyState >= 1) showPlaybackState("paused", "Ready", "Press play or seek to a new position.", "ok");
   else if (video.readyState < 2) waitingPlayback();
   else if (playbackState !== "playing") showPlaybackState("ready", "Ready", "Video data is ready; playback can resume.", "ok");
  };
  loadingPlayback();
  video.onloadstart = loadingPlayback;
  video.onwaiting = waitingPlayback;
  video.onstalled = () => {
   // A stalled network fetch may occur while the browser still has playable
   // buffered frames. Do not label healthy playback as stalled.
   if (video.readyState >= 3 && !video.seeking) return;
   showPlaybackState("stall", "Waiting for data", "The video is taking longer to load. Retry if needed.", "warn");
  };
  video.onseeking = seekingPlayback;
  video.onplaying = () => showPlaybackState("playing", "Playing", "Video is playing.", "ok");
  video.onpause = readyPlayback;
  video.onended = () => {
   positionTouched = true;
   saveBookmark();
   refreshBookmark();
   readyPlayback();
  };
  const rememberPosition = (seeked = false) => {
   if (closed || video.error || !Number.isFinite(video.currentTime)) return;
   if (resumeAt != null) {
    // A user who explicitly seeks or starts playback after an unsuccessful
    // restoration owns the new position. Do not mistake a load reset for it.
    if (!resumeSeekFailed || (!seeked && video.currentTime <= 0)) return;
    resumeAt = null;
    resumeSeekFailed = false;
   }
   lastPlaybackTime = Math.max(0, video.currentTime);
   if (metadataReady && (seeked || lastPlaybackTime > 0)) {
    positionTouched = true;
    refreshBookmark();
   }
  };
  video.ontimeupdate = () => rememberPosition();
  video.onseeked = () => { rememberPosition(true); readyPlayback(); };
  const preservePosition = () => {
   if (resumeAt != null) return;
   if (Number.isFinite(video.currentTime) && video.currentTime > 0) {
    resumeAt = video.currentTime;
   } else if (video.error && lastPlaybackTime > 0) {
    // A media error can reset currentTime before the browser reports it.
    resumeAt = lastPlaybackTime;
   }
  };
  const cancelDiagnostic = () => {
   if (!diagnostic) return;
   const previous = diagnostic;
   diagnostic = null;
   clearTimeout(previous.timer);
   previous.controller.abort();
  };
  video.controls = video.playsInline = true;
  video.preload = "metadata";
  // A poster that has not loaded yet competes with metadata/byte ranges.
  // Reuse only a thumbnail already rendered in History.
  const poster = [...HISTORY_THUMB_TILES.values()].find(entry => entry.row.history_id === row.history_id && entry.state === "loaded");
  if (poster) video.poster = poster.cover.src;
  notice.hidden = true;
  notice.setAttribute("role", "status");
  const updateVariant = () => {
   encodedBtn.setAttribute("aria-pressed", String(!original));
   originalBtn.setAttribute("aria-pressed", String(original));
   encodedBtn.className = "btn sm" + (!original ? " primary" : "");
   originalBtn.className = "btn sm" + (original ? " primary" : "");
   retry.textContent = original ? "Retry original" : "Retry encoded";
   download.textContent = original ? "Download original" : "Download encoded";
   download.href = sourceUrl(original, false, true);
   if (original) video.removeAttribute("poster");
   else if (poster) video.poster = poster.cover.src;
  };
  const choose = (alternate, useOriginal = original) => {
   if (closed || (useOriginal && !row.has_original_source)) return;
   cancelDiagnostic();
   // Retry of the same source restores playback position; original and
   // encoded files can have different trims/durations, so a deliberate
   // source switch starts that file independently at the beginning.
   if (useOriginal === original) preservePosition();
   else {
    saveBookmark();
    resumeAt = null; lastPlaybackTime = 0; positionTouched = false;
   }
   metadataReady = false;
   resumeSeekFailed = false;
   original = useOriginal;
   compatible = alternate;
   diagnosed = false;
   updateVariant();
   refreshBookmark();
   alt.textContent = compatible ? "Retry compatible copy" : "Try compatible copy";
   notice.hidden = true;
   playbackState = null;
   loadingPlayback();
   video.src = sourceUrl(original, alternate);
   video.load();
  };
  const variants = el("div", "cell-actions");
  const encodedBtn = btn("Encoded (output)", () => { if (original) choose(false, false); }, "btn sm primary");
  const originalBtn = btn("Original (before encode)", () => { if (!original) choose(false, true); }, "btn sm");
  originalBtn.disabled = !row.has_original_source;
  variants.append(encodedBtn, originalBtn);
  const sourceHint = el("p", "kpi-meta", row.has_original_source
   ? "Original depends on the recorded Telegram message still being available."
   : "No original Telegram media reference was recorded for this encode.");
  const alt = btn("Try compatible copy", () => choose(true), "btn sm primary");
  const retry = btn("Retry encoded", () => choose(false), "btn sm");
  const download = downloadLink(row.history_id, "Download encoded");
  const resumeBookmark = el("button", "btn sm", "Resume");
  resumeBookmark.type = "button";
  resumeBookmark.addEventListener("click", () => {
   const previous = WATCH_POSITIONS.get(bookmarkKey());
   if (closed || positionTouched || !metadataReady || diagnosed || !Number.isFinite(previous)
       || !Number.isFinite(video.duration) || video.duration <= 0) return;
   resumeAt = previous;
   positionTouched = true;
   restorePosition();
   refreshBookmark();
  });
  actions.append(resumeBookmark, retry, alt);
  updateVariant();
  refreshBookmark();
  notice.append(message);
  video.onerror = () => {
   if (closed || video.error?.code === 1) return;
   preservePosition();
   // One failed source attempt gets one diagnostic. Repeated error events
   // must not overwrite a specific response or initiate another Telegram HEAD.
   if (diagnosed) return;
   diagnosed = true;
   refreshBookmark();
   showPlaybackState("error", "", "", "warn");
   const network = video.error?.code === 2;
   const variantName = original ? "original" : "encoded";
   message.textContent = compatible
    ? `A compatible copy could not be played or is unavailable. You can download the ${variantName} file.`
    : network
     ? `Playback connection failed. Retry the ${variantName} file or try a compatible copy.`
     : "This browser may not support the video's container or codec. Try a compatible copy, if Telegram has one.";
   notice.hidden = false;
   // Only after playback fails: HEAD resolves the Telegram record without
   // downloading video bytes, so an unavailable file isn't blamed on the codec.
   cancelDiagnostic();
   const check = { controller: new AbortController(), alternate: compatible, original };
   diagnostic = check;
   check.timer = setTimeout(() => check.controller.abort(), 5000);
   fetch(sourceUrl(check.original, check.alternate), {
    method: "HEAD", credentials: "same-origin", cache: "no-store",
    signal: check.controller.signal,
   }).then(response => {
    if (closed || diagnostic !== check || check.controller.signal.aborted) return;
    if (response.status === 404) {
     message.textContent = check.alternate
      ? "No compatible copy is available in Telegram."
      : `The ${check.original ? "original" : "encoded"} video is unavailable in Telegram or History.`;
    } else if (response.status === 502 || response.status === 504) {
     message.textContent = "Telegram playback service is temporarily unavailable for this video. Retry later.";
    } else if (response.status === 503 || response.status === 429) {
     message.textContent = "Playback failed and the availability check is temporarily busy. Try playback again shortly.";
    } else if (response.status === 401 || response.status === 403) {
     message.textContent = "The dashboard could not authorize playback. Sign in again if needed.";
    }
   }).catch(() => {}).finally(() => {
    clearTimeout(check.timer);
    if (diagnostic === check) diagnostic = null;
   });
  };
  const restorePosition = () => {
   if (closed) return;
   if (resumeAt != null) {
    const duration = video.duration;
    // Some mobile players briefly report zero duration before usable
    // metadata arrives. Keep the saved seek rather than clamping it to zero.
    if (Number.isFinite(duration) && duration <= 0) {
     resumeSeekFailed = true;
     return;
    }
    const target = Number.isFinite(duration) ? Math.min(resumeAt, Math.max(0, duration - 0.05)) : resumeAt;
    // Some browsers expose metadata before a seek becomes usable. Keep the
    // target for canplay or another retry instead of losing it at time zero.
    try { video.currentTime = target; }
    catch (_) { resumeSeekFailed = true; return; }
    resumeAt = null;
    resumeSeekFailed = false;
   }
   if (Number.isFinite(video.currentTime)) lastPlaybackTime = Math.max(0, video.currentTime);
  };
  video.onloadedmetadata = () => {
   if (closed) return;
   metadataReady = true;
   cancelDiagnostic();
   diagnosed = false;
   notice.hidden = true;
   restorePosition();
   refreshBookmark();
   readyPlayback();
  };
  video.oncanplay = () => {
   if (resumeSeekFailed) restorePosition();
   readyPlayback();
  };
  video.ondurationchange = () => {
   if (resumeSeekFailed) restorePosition();
   refreshBookmark();
  };
  video.src = sourceUrl();
  const tools = el("div", "toolbar");
  // Keep recovery controls available even when playback stalls without firing error.
  tools.append(download, actions);
  dialog.append(variants, sourceHint, video, playbackStatus, tools, notice);
  dialog.addEventListener("close", () => {
   if (closed) return;
   saveBookmark();
   closed = true;
   historyWatchCount = Math.max(0, historyWatchCount - 1);
   cancelDiagnostic();
   video.pause();
   video.removeAttribute("src");
   video.load();
   pumpHistoryThumbs();
  });
 }
 async function compareFrames(saved = false, getAttempt = null, remembered = null) {
  const ac = new AbortController();
  const dialog = studio("Before vs. After"), status = el("p", "kpi-meta", "Extracting midpoint frames…");
  dialog.classList.add("compare-dialog");
  let closed = false, timedOut = false, onAbort;
  dialog.addEventListener("close", () => { closed = true; ac.abort(); }, { once: true });
  dialog.append(status);
  // A live comparison can require two bounded FFmpeg seeks. Allow that work
  // time to finish, but do not leave a mobile dialog stranded on a hung
  // response, body read or image decode. A saved pair needs no extraction.
  const stopped = new Promise((_, reject) => {
   onAbort = () => reject(Object.assign(new Error("Comparison interrupted"), { name: "AbortError" }));
   ac.signal.addEventListener("abort", onAbort, { once: true });
  });
  const deadline = setTimeout(() => { timedOut = true; ac.abort(); }, saved ? 15000 : 30000);
  try {
   const attempt = getAttempt?.();
   // A deliberate refresh is a new capture, not a new viewing session.
   // Keep controls only for the same known live attempt.
   const retainedView = !saved && attempt && remembered?.attempt === attempt ? remembered : null;
   const requireCurrentAttempt = () => {
    if (!saved && getAttempt && getAttempt() !== attempt) {
     throw Object.assign(new Error("The active encode changed"), {status:409});
    }
   };
   const query = saved ? "?saved=1" : "?live=1" + (attempt ? "&preview_id=" + encodeURIComponent(attempt) : "");
   const pair = await Promise.race([req("/api/encode/compare" + query, undefined, ac.signal), stopped]);
   if (ac.signal.aborted) return;
   requireCurrentAttempt();
   if (!pair || typeof pair.before !== "string" || !pair.before || typeof pair.after !== "string" || !pair.after) {
    throw new Error("Incomplete comparison");
   }
   const modes = el("div", "split-modes");
   modes.setAttribute("role", "group");
   modes.setAttribute("aria-label", "Comparison view mode");
   const modeBtns = {};

   const stage = el("div", "split-view");
   const after = el("img", "split-img split-after");
   const before = el("img", "split-img split-before");
   after.alt = "Encoded"; before.alt = "Original";
   after.draggable = before.draggable = false;
   // A successful HTTP response can still contain an undecodable frame.
   // Do not reveal comparison controls until both images have loaded.
   const loadImage = (img, src) => new Promise((resolve, reject) => {
    const cleanup = () => {
     ac.signal.removeEventListener("abort", aborted);
     img.removeEventListener?.("load", loaded);
     img.removeEventListener?.("error", failed);
    };
    const failed = () => {
     cleanup();
     reject(Object.assign(new Error("Comparison image decode failed"), { code: "comparison_decode" }));
    };
    const loaded = () => {
     if (!(img.naturalWidth > 0 && img.naturalHeight > 0)) return failed();
     cleanup();
     resolve();
    };
    const aborted = () => { cleanup(); reject(ac.signal.reason); };
    if (ac.signal.aborted) return aborted();
    ac.signal.addEventListener("abort", aborted, { once: true });
    img.addEventListener("load", loaded, { once: true });
    img.addEventListener("error", failed, { once: true });
    img.src = src;
    if (img.complete) loaded();
   });
   await Promise.race([Promise.all([loadImage(before, pair.before), loadImage(after, pair.after)]), stopped]);
   if (ac.signal.aborted) return;
   // The server checked ownership before returning, but the browser may have
   // received a newer encode's telemetry while the JPEG images were decoding.
   requireCurrentAttempt();
   stage.style.aspectRatio = `${before.naturalWidth} / ${before.naturalHeight}`;
   const originalRatio = before.naturalWidth / before.naturalHeight;
   const encodedRatio = after.naturalWidth / after.naturalHeight;
   const geometryDiffers = Math.abs(originalRatio - encodedRatio) / Math.max(originalRatio, encodedRatio) > 0.015;
   // These are the decoded preview dimensions, not the full video streams.
   const info = el("div", "compare-info");
   // Only display measured presentation times; report/legacy comparisons may
   // contain images without a trustworthy decoded-frame timestamp.
   const clock = sec => {
    if (typeof sec !== "number" || sec < 0 || !Number.isSafeInteger(Math.round(sec * 1000))) return null;
    const ms = Math.round(sec * 1000), whole = Math.floor(ms / 1000);
    const h = Math.floor(whole / 3600), m = Math.floor(whole % 3600 / 60), s = whole % 60;
    const pad = n => String(n).padStart(2, "0");
    return (h ? `${pad(h)}:` : "") + `${pad(m)}:${pad(s)}.${String(ms % 1000).padStart(3, "0")}`;
   };
   const times = pair.frame_times;
   const beforeClock = clock(times?.before_seconds), afterClock = clock(times?.after_seconds);
   const difference = times?.alignment_error_ms;
   const measured = !saved && beforeClock !== null && afterClock !== null
    && Number.isInteger(difference) && difference >= 0 && difference <= 250;
   for (const [label, img, time] of [["Original preview", before, beforeClock], ["Encoded preview", after, afterClock]]) {
    const item = el("div", "compare-info-card");
    item.append(el("span", "kpi-meta", label), el("strong", "num", `${img.naturalWidth} × ${img.naturalHeight}`));
    if (measured) item.append(el("span", "kpi-meta compare-frame-time", `Frame @ ${time}`));
    info.append(item);
   }
   const timingNote = el("p", "kpi-meta compare-timing-note", measured
    ? `Mapped original frame is ${difference} ms from the encoded moment. Timestamps use each file's timeline; trims and frame rates may differ.`
    : "");
   timingNote.hidden = !measured;
   const header = el("div", "compare-toolbar");
   const context = el("span", "pill info", saved ? "Saved comparison" : "Captured frames");
   const expand = el("button", "btn sm ghost", "Expand view");
   expand.type = "button";
   let expanded = Boolean(retainedView?.expanded);
   const syncExpanded = () => {
    dialog.classList.toggle("compare-expanded", expanded);
    expand.setAttribute("aria-pressed", String(expanded));
    expand.textContent = expanded ? "Normal view" : "Expand view";
   };
   syncExpanded();
   expand.addEventListener("click", () => {
    expanded = !expanded;
    syncExpanded();
   }, { signal: ac.signal });
   header.append(context);
   if (!saved) {
    const refreshPair = el("button", "btn sm", "Refresh pair");
    refreshPair.type = "button";
    refreshPair.addEventListener("click", () => {
     dialog.close();
     return compareFrames(false, getAttempt, {
      attempt, mode, splitPct, flipSide: flipPointer === null ? flipSide : flipPrev, expanded,
     });
    }, { signal: ac.signal });
    header.append(refreshPair);
   }
   header.append(expand);
   const geometryNote = el("p", "compare-geometry-note", "Preview aspect ratios differ. Use Side by side or Stacked to inspect each frame without relying on alignment.");
   geometryNote.hidden = !geometryDiffers;

   const divider = el("div", "split-divider");
   divider.setAttribute("aria-hidden", "true");
   const handle = el("span", "split-handle");
   const grip = svg("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" });
   grip.append(svg("path", { d: "M9 7l-5 5 5 5M15 7l5 5-5 5", fill: "none", stroke: "currentColor", "stroke-width": "2.2", "stroke-linecap": "round", "stroke-linejoin": "round" }));
   handle.append(grip);
   divider.append(handle);

   const badgeLeft = el("span", "split-badge split-badge-left", "Original");
   const badgeRight = el("span", "split-badge split-badge-right", "Encoded");
   stage.append(after, before, divider, badgeLeft, badgeRight);

   const range = el("input", "split-range");
   range.type = "range"; range.min = "0"; range.max = "100"; range.step = "0.5"; range.value = "50";
   range.setAttribute("aria-label", "Before vs. After split position");
   const splitTools = el("div", "split-tools");
   const splitReadout = el("div", "split-readout num");
   const shortcuts = el("div", "split-shortcuts");
   for (const [value, label] of [[100, "Original"], [50, "50 / 50"], [0, "Encoded"]]) {
    const b = el("button", "btn sm ghost", label);
    b.type = "button";
    b.addEventListener("click", () => setSplit(value), { signal: ac.signal });
    shortcuts.append(b);
   }
   splitTools.append(splitReadout, range, shortcuts);

   const flipBtn = el("button", "btn sm split-flip-btn", "Showing Encoded · Tap or hold for Original");
   flipBtn.type = "button";
   flipBtn.hidden = true;

   const stacked = el("div", "split-stacked");
   stacked.hidden = true;
   const mkStackItem = (label, src, alt) => {
    const wrap = el("figure", "split-stack-item");
    const cap = el("figcaption", "split-stack-label", label);
    const pic = el("img");
    pic.alt = alt; pic.src = src; pic.draggable = false;
    wrap.append(cap, pic);
    return wrap;
   };
   stacked.append(
    mkStackItem("Original", pair.before, "Original"),
    mkStackItem("Encoded", pair.after, "Encoded")
   );

   const hint = el("div", "card-label split-hint", "Drag the image or slider · Original left · Encoded right");

   const preferred = retainedView?.mode;
   // Mismatched aspect ratios should never silently restore an overlay.
   // Both side-by-side and stacked views remain safe for any geometry.
   const defaultMode = ["side", "stacked"].includes(preferred) ? preferred
    : geometryDiffers ? "side" : preferred === "flip" ? "flip" : "slider";
   let mode = defaultMode;
   let splitPct = Number.isFinite(retainedView?.splitPct) ? retainedView.splitPct : 50;
   let flipSide = retainedView?.flipSide === "original" ? "original" : "encoded";
   let dragging = false;
   let dragPointer = null;
   let flipDownAt = 0;
   let flipPrev = "encoded";
   let flipPointer = null;

   const setSplit = (val) => {
    splitPct = Math.max(0, Math.min(100, Number.isFinite(val) ? val : 50));
    if (mode === "slider") {
     before.style.clipPath = `inset(0 ${(100 - splitPct).toFixed(2)}% 0 0)`;
    }
    divider.style.left = `${splitPct.toFixed(2)}%`;
    range.value = String(splitPct);
    const describe = `${Math.round(splitPct)}% Original · ${100 - Math.round(splitPct)}% Encoded`;
    splitReadout.textContent = describe;
    range.setAttribute("aria-valuetext", describe);
   };
   const applyFlip = (side) => {
    flipSide = side === "original" ? "original" : "encoded";
    const showOrig = flipSide === "original";
    before.style.clipPath = showOrig ? "inset(0 0 0 0)" : "inset(0 100% 0 0)";
    badgeLeft.hidden = !showOrig;
    badgeRight.hidden = showOrig;
    flipBtn.textContent = showOrig
     ? "Showing Original · Tap or release for Encoded"
     : "Showing Encoded · Tap or hold for Original";
    flipBtn.setAttribute("aria-pressed", String(showOrig));
   };
   const setMode = (next) => {
    mode = next;
    for (const [k, b] of Object.entries(modeBtns)) b.setAttribute("aria-pressed", String(k === mode));
    dragging = false;
    dragPointer = null;
    flipPointer = null;
    stage.classList.remove("is-dragging");
    stage.classList.toggle("is-flip", mode === "flip");
    const showBoth = mode === "stacked" || mode === "side";
    stage.hidden = showBoth;
    stacked.hidden = !showBoth;
    stacked.classList.toggle("is-side-by-side", mode === "side");
    divider.hidden = mode !== "slider";
    splitTools.hidden = mode !== "slider";
    range.hidden = mode !== "slider";
    flipBtn.hidden = mode !== "flip";
    if (mode === "slider") {
     badgeLeft.hidden = false;
     badgeRight.hidden = false;
     setSplit(splitPct);
     hint.textContent = "Drag the image or slider · Original left · Encoded right";
    } else if (mode === "flip") {
     applyFlip(flipSide);
     hint.textContent = "Tap to toggle or press and hold to peek";
    } else {
     hint.textContent = mode === "side" ? "Original left · Encoded right · Each frame keeps its own aspect ratio" : "Original above · Encoded below";
    }
   };

   for (const [id, lbl] of [["slider", "Slider"], ["flip", "Flip"], ["side", "Side by side"], ["stacked", "Stacked"]]) {
    const mb = el("button", "split-mode-btn", lbl);
    mb.type = "button";
    mb.dataset.mode = id;
    mb.setAttribute("aria-pressed", String(id === mode));
    mb.addEventListener("click", () => setMode(id), { signal: ac.signal });
    modeBtns[id] = mb;
    modes.append(mb);
   }

   const updateFromClientX = (clientX) => {
    const rect = stage.getBoundingClientRect();
    if (rect.width > 0) setSplit(((clientX - rect.left) / rect.width) * 100);
   };
   const startFlipPress = (target, e) => {
    if (flipPointer !== null) return;
    flipPointer = e.pointerId;
    flipDownAt = Date.now();
    flipPrev = flipSide;
    try { target.setPointerCapture?.(e.pointerId); } catch (_) {}
    applyFlip(flipPrev === "original" ? "encoded" : "original");
   };
   const endFlipPress = (target, e, cancelled = false) => {
    if (flipPointer !== e.pointerId) return;
    flipPointer = null;
    try { target.releasePointerCapture?.(e.pointerId); } catch (_) {}
    if (cancelled || Date.now() - flipDownAt >= 220) applyFlip(flipPrev);
   };

   stage.addEventListener("pointerdown", (e) => {
    if (e.button != null && e.pointerType === "mouse" && e.button !== 0) return;
    if (mode === "slider") {
     if (dragging) return;
     dragging = true;
     dragPointer = e.pointerId;
     stage.classList.add("is-dragging");
     try { stage.setPointerCapture?.(e.pointerId); } catch (_) {}
     updateFromClientX(e.clientX);
    } else if (mode === "flip") {
     startFlipPress(stage, e);
    }
   }, { signal: ac.signal });
   stage.addEventListener("pointermove", (e) => {
    if (mode === "slider" && dragging && e.pointerId === dragPointer) updateFromClientX(e.clientX);
   }, { signal: ac.signal });
   const stopStagePointer = (e, cancelled) => {
    if (mode === "slider") {
     if (dragging && e.pointerId === dragPointer) {
      dragging = false;
      dragPointer = null;
      stage.classList.remove("is-dragging");
      try { stage.releasePointerCapture?.(e.pointerId); } catch (_) {}
     }
    } else if (mode === "flip") {
     endFlipPress(stage, e, cancelled);
    }
   };
   stage.addEventListener("pointerup", (e) => stopStagePointer(e, false), { signal: ac.signal });
   stage.addEventListener("pointercancel", (e) => stopStagePointer(e, true), { signal: ac.signal });

   flipBtn.addEventListener("pointerdown", (e) => {
    if (e.button != null && e.pointerType === "mouse" && e.button !== 0) return;
    startFlipPress(flipBtn, e);
   }, { signal: ac.signal });
   flipBtn.addEventListener("pointerup", (e) => endFlipPress(flipBtn, e, false), { signal: ac.signal });
   flipBtn.addEventListener("pointercancel", (e) => endFlipPress(flipBtn, e, true), { signal: ac.signal });
   for (const target of [stage, flipBtn]) {
    target.addEventListener("lostpointercapture", (e) => {
     if (target === stage && mode === "slider") stopStagePointer(e, true);
     else endFlipPress(target, e, true);
    }, { signal: ac.signal });
   }
   flipBtn.addEventListener("click", (e) => {
    if (e.detail === 0) applyFlip(flipSide === "original" ? "encoded" : "original");
   }, { signal: ac.signal });

   range.addEventListener("input", () => setSplit(Number(range.value)), { signal: ac.signal });
   setMode(defaultMode);
   status.replaceWith(header, info, timingNote, geometryNote, modes, stage, splitTools, flipBtn, stacked, hint);
  } catch (e) {
   if (closed || (!timedOut && (ac.signal.aborted || e?.name === "AbortError"))) return;
   // Free a sibling image load if the other image failed.
   ac.abort();
   status.setAttribute("role", "alert");
   status.textContent = timedOut ? "Comparison timed out. Try again."
    : e?.status === 404
    ? (saved ? "No comparison is saved yet." : "The active comparison is unavailable. Try again during encoding, or open the last saved comparison.")
    : e?.status === 409 ? "The encode or available frame range changed. Try the current comparison again."
    : e?.code === "comparison_decode" ? "Could not decode both comparison images."
    : saved ? "Could not load the saved comparison. Try again." : "Could not load the comparison. Try again.";
   const actions = el("div", "toolbar");
   actions.append(btn("Try again", () => { dialog.close(); return compareFrames(saved, getAttempt, remembered); }, "btn sm primary"));
   if (!saved) actions.append(btn("Last saved comparison", () => { dialog.close(); return compareFrames(true); }, "btn sm"));
   dialog.append(actions);
  } finally {
   clearTimeout(deadline);
   ac.signal.removeEventListener("abort", onAbort);
  }
 }
 const LIVE = {
  mounted: false,
  jobId: null,
  previewId: null,
  active: false,
  paused: false,
  hasSavedComparison: false,
  timer: null,
  ageTimer: null,
  ctrl: null,
  inFlight: false,
  requestManual: false,
  badge: null,
  gen: 0,
  pendingManual: false,
  objectUrl: null,
  lastFrameSec: null,
  lastUpdatedAt: null,
  errorState: null,
  hasFrame: false,
  els: null,
 };
 const clearLiveTimer = () => {
  clearTimeout(LIVE.timer);
  LIVE.timer = null;
 };
 const abortLiveFetch = () => {
  LIVE.gen += 1;
  LIVE.inFlight = false;
  LIVE.requestManual = false;
  if (LIVE.ctrl) {
   const c = LIVE.ctrl;
   LIVE.ctrl = null;
   c.abort();
  }
 };
 const revokeLiveUrl = () => {
  if (LIVE.objectUrl) {
   URL.revokeObjectURL(LIVE.objectUrl);
   LIVE.objectUrl = null;
  }
 };
 const discardLiveFrame = (placeholderText) => {
  revokeLiveUrl();
  LIVE.hasFrame = false;
  LIVE.lastFrameSec = null;
  LIVE.lastUpdatedAt = null;
  LIVE.errorState = null;
  if (LIVE.els) {
   LIVE.els.img.hidden = true;
   LIVE.els.img.removeAttribute("src");
   LIVE.els.stage.style.aspectRatio = "";
   LIVE.els.placeholder.textContent = placeholderText;
   LIVE.els.placeholder.hidden = false;
   updateLiveFrameMeta();
  }
 };
 const resetLiveFrame = (placeholderText = "Loading frame…") => {
  abortLiveFetch();
  LIVE.pendingManual = false;
  discardLiveFrame(placeholderText);
 };
 const shouldAutoRefreshLive = () => (
  S.view === "live" &&
  LIVE.mounted &&
  LIVE.active &&
  !LIVE.paused &&
  !document.hidden &&
  S.liveIntervalMs > 0
 );
 const renderLiveBadge = () => {
  if (!LIVE.els || !LIVE.badge) return;
  let { label, cls } = LIVE.badge;
  const manualOnly = S.liveIntervalMs === 0;
  if (label === "Live" && manualOnly) { label = "Auto off"; cls = ""; }
  else if (label === "Live" && LIVE.lastUpdatedAt &&
           Date.now() - LIVE.lastUpdatedAt.getTime() >= Math.max(12000, 2 * S.liveIntervalMs + 3000)) {
   // An automatic request may be slow without raising a network error.
   // Distinguish an ageing still from a genuinely fresh live preview.
   label = "Delayed frame"; cls = "warn";
  }
  else if (label === "Retrying…" || label === "Last frame · retrying…" || label === "Last frame · refresh") {
   if (manualOnly || LIVE.paused) label = LIVE.hasFrame ? "Last frame · refresh" : "Refresh needed";
   else if (label === "Last frame · refresh") label = "Last frame · retrying…";
  }
  const b = LIVE.els.frameBadge, classes = "pill" + (cls ? " " + cls : "");
  if (b.textContent !== label) b.textContent = label;
  if (b.className !== classes) b.className = classes;
 };
 const setLiveBadge = (label, cls = "") => {
  LIVE.badge = { label, cls };
  renderLiveBadge();
 };
 const fmtClockHMS = (d) => (
  d instanceof Date && !Number.isNaN(d.getTime())
   ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })
   : "—"
 );
 const clearLiveAgeTimer = () => {
  clearInterval(LIVE.ageTimer);
  LIVE.ageTimer = null;
 };
 const updateLiveFrameAge = () => {
  const ageEl = LIVE.els?.frameAge;
  if (!ageEl) return;
  const known = LIVE.lastUpdatedAt instanceof Date && Number.isFinite(LIVE.lastUpdatedAt.getTime());
  const seconds = known ? Math.max(0, Math.floor((Date.now() - LIVE.lastUpdatedAt.getTime()) / 1000)) : null;
  const text = seconds == null ? "Age —" : seconds < 60 ? `Age ${seconds}s` : `Age ${fmtDur(seconds)}`;
  if (ageEl.textContent !== text) ageEl.textContent = text;
  renderLiveBadge();
 };
 const syncLiveAgeTimer = () => {
  updateLiveFrameAge();
  if (!LIVE.mounted || !LIVE.active || document.hidden || !LIVE.hasFrame || !LIVE.lastUpdatedAt || !LIVE.els?.frameAge) {
   clearLiveAgeTimer();
   return;
  }
  if (LIVE.ageTimer == null) LIVE.ageTimer = setInterval(updateLiveFrameAge, 1000);
 };
 const updateLiveFrameMeta = () => {
  if (!LIVE.els) return;
  LIVE.els.framePos.textContent = LIVE.lastFrameSec != null ? `Frame @ ${fmtDur(LIVE.lastFrameSec)}` : "Frame @ —";
  LIVE.els.frameUpdated.textContent = LIVE.lastUpdatedAt ? `Updated ${fmtClockHMS(LIVE.lastUpdatedAt)}` : "Not updated yet";
  syncLiveAgeTimer();
 };
 const scheduleLiveTimer = (reset = false) => {
  if (reset) clearLiveTimer();
  if (!shouldAutoRefreshLive() || LIVE.inFlight) {
   clearLiveTimer();
   return;
  }
  if (LIVE.timer) return;
  LIVE.timer = setTimeout(() => {
   LIVE.timer = null;
   if (shouldAutoRefreshLive()) fetchLiveFrame(false);
  }, S.liveIntervalMs);
 };
 async function fetchLiveFrame(manual = false) {
  if (S.view !== "live" || !LIVE.mounted || !LIVE.active || document.hidden) return;
  if (LIVE.inFlight) {
   if (manual) {
    LIVE.pendingManual = true;
    setLiveBadge("Refreshing…", "info");
   }
   return;
  }
  LIVE.inFlight = true;
  LIVE.requestManual = manual;
  clearLiveTimer();
  const ctrl = new AbortController();
  LIVE.ctrl = ctrl;
  const myGen = ++LIVE.gen;
  const myJobId = LIVE.jobId;
  if (manual || !LIVE.hasFrame) setLiveBadge(LIVE.hasFrame ? "Refreshing…" : "Loading frame…", "info");
  let nextUrl = null;
  let timedOut = false, onAbort;
  // A mobile connection or the image decoder can stall after the previous
  // frame. Bound the whole request, including blob reading and image decode.
  const stopped = new Promise((_, reject) => {
   onAbort = () => {
    const error = new Error("Preview interrupted");
    error.name = "AbortError";
    reject(error);
   };
   ctrl.signal.addEventListener("abort", onAbort, { once: true });
  });
  const deadline = setTimeout(() => { timedOut = true; ctrl.abort(); }, 15000);
  try {
   const url = "/api/encode/preview?t=" + Date.now() + (manual ? "&fresh=1" : "") +
    (LIVE.previewId ? "&preview_id=" + encodeURIComponent(LIVE.previewId) : "");
   const res = await Promise.race([fetch(url, {
    cache: "no-store",
    credentials: "same-origin",
    signal: ctrl.signal,
   }), stopped]);
   if (res.status === 401) {
    LIVE.active = false;
    clearLiveTimer();
    closeSSE();
    location.replace("/login");
    return;
   }
   if (res.status === 409) {
    if (ctrl.signal.aborted || LIVE.gen !== myGen || S.view !== "live" || !LIVE.mounted || LIVE.jobId !== myJobId) return;
    // A conflict means the source/attempt changed, not a transient outage.
    // Drop the obsolete picture without aborting the retry lifecycle.
    discardLiveFrame(LIVE.paused ? "Preview source changed. Refresh to retry." : "Preview source changed. Waiting for a new frame…");
    LIVE.errorState = "retrying";
    setLiveBadge("Source changed", "warn");
    return;
   }
   if (!res.ok) throw new Error(`HTTP ${res.status}`);
   const secHdr = res.headers.get("X-Frame-Seconds");
   const parsedSec = secHdr != null && secHdr !== "" && Number.isFinite(Number(secHdr)) ? Number(secHdr) : null;
   const isStale = res.headers.get("X-Frame-Stale") === "1";
   const ageHdr = res.headers.get("X-Frame-Age-Seconds");
   const ageSec = isStale && ageHdr != null && ageHdr !== "" && Number.isFinite(Number(ageHdr)) && Number(ageHdr) >= 0
    ? Number(ageHdr) : null;
   const blob = await Promise.race([res.blob(), stopped]);
   if (ctrl.signal.aborted || LIVE.gen !== myGen || S.view !== "live" || !LIVE.mounted || LIVE.jobId !== myJobId) return;
   nextUrl = URL.createObjectURL(blob);
   const loader = new Image();
   loader.src = nextUrl;
   const waitForImage = () => new Promise((resolve, reject) => {
    const failed = () => reject(new Error("Frame decode failed"));
    if (loader.complete) return loader.naturalWidth > 0 ? resolve() : failed();
    loader.onload = resolve;
    loader.onerror = failed;
   });
   const decode = async () => {
    if (typeof loader.decode === "function") {
     try { await loader.decode(); }
     catch (_) { await waitForImage(); }
    } else {
     await waitForImage();
    }
   };
   await Promise.race([decode(), stopped]);
   if (ctrl.signal.aborted || LIVE.gen !== myGen || S.view !== "live" || !LIVE.mounted || LIVE.jobId !== myJobId) {
    URL.revokeObjectURL(nextUrl);
    nextUrl = null;
    return;
   }
   const prevUrl = LIVE.objectUrl;
   LIVE.objectUrl = nextUrl;
   nextUrl = null;
   // Let the fully decoded frame set its display shape. CSS caps the stage
   // height and contains the image, so tall phone captures remain whole.
   const width = loader.naturalWidth, height = loader.naturalHeight;
   LIVE.els.stage.style.aspectRatio = width > 0 && height > 0 ? `${width} / ${height}` : "";
   LIVE.els.img.src = LIVE.objectUrl;
   LIVE.els.img.hidden = false;
   LIVE.els.placeholder.hidden = true;
   LIVE.hasFrame = true;
   if (prevUrl) URL.revokeObjectURL(prevUrl);
   LIVE.lastFrameSec = parsedSec;
   LIVE.lastUpdatedAt = isStale ? (ageSec == null ? null : new Date(Date.now() - ageSec * 1000)) : new Date();
   LIVE.errorState = isStale ? "retrying" : null;
   if (isStale) setLiveBadge(!LIVE.paused && S.liveIntervalMs > 0 ? "Last frame · retrying…" : "Last frame · refresh", "warn");
   else setLiveBadge(LIVE.paused ? "Paused" : "Live", LIVE.paused ? "warn" : "ok");
   updateLiveFrameMeta();
  } catch (err) {
   if (nextUrl) { URL.revokeObjectURL(nextUrl); nextUrl = null; }
   if (err && err.name === "AbortError" && !timedOut) return;
   if (LIVE.gen !== myGen || S.view !== "live" || !LIVE.mounted || LIVE.jobId !== myJobId) return;
   LIVE.errorState = "retrying";
   setLiveBadge("Retrying…", "warn");
   if (!LIVE.hasFrame && LIVE.els) {
    LIVE.els.placeholder.textContent = "Waiting for next preview frame (retrying…)";
    LIVE.els.placeholder.hidden = false;
   }
  } finally {
   clearTimeout(deadline);
   ctrl.signal.removeEventListener("abort", onAbort);
   if (LIVE.gen === myGen) {
    if (LIVE.ctrl === ctrl) LIVE.ctrl = null;
    LIVE.inFlight = false;
    LIVE.requestManual = false;
    if (LIVE.pendingManual && S.view === "live" && LIVE.mounted && LIVE.active) {
     LIVE.pendingManual = false;
     fetchLiveFrame(true);
    } else {
     scheduleLiveTimer(true);
    }
   }
  }
 }
 function teardownLive() {
  clearLiveTimer();
  clearLiveAgeTimer();
  abortLiveFetch();
  LIVE.pendingManual = false;
  revokeLiveUrl();
  LIVE.mounted = false;
  LIVE.active = false;
  LIVE.paused = false;
  LIVE.jobId = null;
  LIVE.previewId = null;
  LIVE.hasFrame = false;
  LIVE.lastFrameSec = null;
  LIVE.lastUpdatedAt = null;
  LIVE.errorState = null;
  LIVE.badge = null;
  LIVE.els = null;
 }
 const setLiveInterval = interval => {
  const prev = S.liveIntervalMs;
  S.liveIntervalMs = interval;
  try { localStorage.setItem("enc_live_interval_ms", String(interval)); } catch (_) {}
  clearLiveTimer();
  // Turning Auto off freezes a displayed frame immediately. An explicit
  // manual request (including one queued behind an automatic request) is
  // still owned by the user; initial loading with no still may finish once.
  if (interval === 0 && LIVE.hasFrame && LIVE.inFlight && !LIVE.requestManual) {
   const manual = LIVE.pendingManual;
   abortLiveFetch();
   if (manual) {
    LIVE.pendingManual = false;
    fetchLiveFrame(true);
   } else if (LIVE.errorState === "retrying") {
    setLiveBadge("Last frame · retrying…", "warn");
   } else {
    setLiveBadge(LIVE.paused ? "Paused" : "Live", LIVE.paused ? "warn" : "ok");
   }
  }
  renderLiveBadge();
  if (interval > 0 && shouldAutoRefreshLive()) {
   if (prev === 0) {
    if (LIVE.hasFrame && !LIVE.inFlight) setLiveBadge("Refreshing…", "info");
    fetchLiveFrame(false);
   } else scheduleLiveTimer(true);
  }
 };
 function mountLive() {
  const refreshBtn = btn("Refresh Now", () => fetchLiveFrame(true), "btn sm primary");
  const intervalSel = el("select");
  intervalSel.setAttribute("aria-label", "Live preview auto-refresh interval");
  intervalSel.setAttribute("aria-describedby", "live-refresh-hint");
  for (const [v, l] of [[3000, "Auto: 3s"], [5000, "Auto: 5s"], [10000, "Auto: 10s"], [0, "Auto: Off"]]) {
   const o = new Option(l, String(v));
   o.selected = S.liveIntervalMs === v;
   intervalSel.add(o);
  }
  intervalSel.addEventListener("change", () => setLiveInterval(Number(intervalSel.value)));
  const compareBtn = btn("Compare frames", () => compareFrames(false, () => LIVE.previewId), "btn sm");
  const toggleBtn = btn("Pause encode", async () => {
   if (!LIVE.jobId) return;
   const action = LIVE.paused ? "resume" : "pause";
   await mutate("/api/encode/" + action, { id: LIVE.jobId }, action === "pause" ? "Encode paused" : "Encode resumed");
  }, "btn sm");
  for (const control of [refreshBtn, intervalSel, compareBtn, toggleBtn]) control.classList.add("live-preview-control");
  $("view-actions").replaceChildren(refreshBtn, intervalSel, compareBtn, toggleBtn);

  const root = el("div", "live-view");
  const layout = el("div", "live-layout");

  const vpCard = el("section", "card live-viewport-card");
  const vpHead = el("div", "card-label");
  const frameBadge = el("span", "pill info", "Loading frame…");
  frameBadge.setAttribute("role", "status");
  vpHead.append(el("span", "", "Live Frame"), frameBadge);
  const stage = el("div", "live-stage");
  const img = el("img", "live-frame-xl");
  img.alt = "Current encoded video frame";
  img.hidden = true;
  const placeholder = el("div", "live-placeholder", "Loading frame…");
  stage.append(img, placeholder);
  const frameMeta = el("div", "live-frame-meta num");
  const framePos = el("span", "", "Frame @ —");
  const frameUpdated = el("span", "", "Not updated yet");
  // On a narrow portrait screen the frame can fill most of the viewport.
  // Keep the essential encode progress visible without a scroll to telemetry.
  const quick = el("div", "live-quick-stats");
  quick.setAttribute("aria-label", "Encode summary");
  const quickMetric = label => {
   const cell = el("div"), value = el("strong", "num", "—");
   cell.append(el("span", "", label), value);
   quick.append(cell);
   return value;
  };
  const quickPct = quickMetric("Progress"), quickSpeed = quickMetric("Speed"), quickEta = quickMetric("ETA");
  const frameAge = el("span", "live-frame-age", "Age —");
  frameMeta.append(framePos, frameUpdated, frameAge);
  const refreshHint = el("p", "live-refresh-hint", "Auto refresh waits for the previous frame request to finish. Off keeps the last frame; Refresh Now captures one.");
  refreshHint.id = "live-refresh-hint";
  vpCard.append(vpHead, quick, stage, frameMeta, refreshHint);

  const telCard = el("section", "card live-telemetry-card");
  const telHead = el("div", "card-label");
  const stateBadge = el("span", "pill ok", "Encoding");
  telHead.append(el("span", "", "Encode Telemetry"), stateBadge);
  const jobHead = el("div", "live-job-head");
  const presetName = el("div", "live-preset-name", "Active Encode");
  const presetBadge = el("span", "pill info");
  presetBadge.hidden = true;
  const codecBadge = el("span", "pill mono");
  codecBadge.hidden = true;
  const categoryBadge = el("span", "pill crit", "🔞 NSFW");
  categoryBadge.hidden = true;
  const scanBadge = el("span", "pill");
  scanBadge.hidden = true;
  jobHead.append(presetName, presetBadge, codecBadge, categoryBadge, scanBadge);
  const pctRow = el("div", "live-pct-row num");
  const pctVal = el("div", "live-pct", "—");
  const videoTs = el("div", "live-ts", "— / —");
  pctRow.append(pctVal, videoTs);
  const pbar = svgBar(0, true);
  const pbarFill = pbar.querySelector(".pbar-fill");
  const mkMetric = (label) => {
   const box = el("div", "live-metric");
   const val = el("strong", "num", "—");
   box.append(el("span", "", label), val);
   return { box, val };
  };
  const mFps = mkMetric("FPS");
  const mSpeed = mkMetric("Speed");
  const mBitrate = mkMetric("Bitrate");
  const mEta = mkMetric("ETA");
  const metricsGrid = el("div", "live-metrics-grid");
  metricsGrid.append(mFps.box, mSpeed.box, mBitrate.box, mEta.box);
  const metaList = el("div", "live-meta-list num");
  const elapsedRow = el("div", "live-meta-row");
  const elapsedVal = el("strong", "", "—");
  elapsedRow.append(el("span", "", "Elapsed"), elapsedVal);
  const sizeRow = el("div", "live-meta-row");
  const sizeVal = el("strong", "", "—");
  sizeRow.append(el("span", "", "Size"), sizeVal);
  sizeRow.hidden = true;
  metaList.append(elapsedRow, sizeRow);
  telCard.append(telHead, jobHead, pctRow, pbar, metricsGrid, metaList);

  layout.append(vpCard, telCard);

  const idleCard = el("section", "card live-idle-card");
  const idleBadge = el("span", "pill", "Idle");
  const idleTitle = el("h2", "", "No active encode running");
  const idleText = el("p", "", "Live frames appear automatically when an encode job starts. Downloads and uploads are tracked on Overview.");
  const idleActions = el("div", "live-idle-actions");
  const idleOverviewBtn = btn("Open Overview", () => go("overview"), "btn sm ghost");
  const idleCompareBtn = btn("Last saved comparison", () => compareFrames(true), "btn sm primary");
  idleCompareBtn.hidden = true;
  idleActions.append(idleOverviewBtn, idleCompareBtn);
  idleCard.append(idleBadge, idleTitle, idleText, idleActions);

  root.append(layout, idleCard);
  $("view-root").replaceChildren(root);

  LIVE.els = {
   root, layout, idleCard, idleBadge, idleTitle, idleText, idleCompareBtn,
   refreshBtn, intervalSel, compareBtn, toggleBtn,
   frameBadge, stage, img, placeholder, framePos, frameUpdated, frameAge, quickPct, quickSpeed, quickEta,
   stateBadge, presetName, presetBadge, codecBadge, categoryBadge, scanBadge, pctVal, videoTs, pbar, pbarFill,
   fps: mFps.val, speed: mSpeed.val, bitrate: mBitrate.val, eta: mEta.val,
   elapsedVal, sizeRow, sizeVal,
  };
  LIVE.mounted = true;
 }
 function updateLive(ov) {
  if (!ov) return;
  updateChrome(ov);
  if (!LIVE.mounted || !LIVE.els || !LIVE.els.root.isConnected) mountLive();
  const e = LIVE.els;
  const job = ov.active_job && ov.active_job.stage === "encode" ? ov.active_job : null;
  const wasActive = LIVE.active;
  const wasPaused = LIVE.paused;
  const prevJobId = LIVE.jobId;
  const prevPreviewId = LIVE.previewId;
  LIVE.hasSavedComparison = Boolean(ov.has_saved_comparison);

  if (!job) {
   stopProgressMotion("live:encode");
   if (wasActive || LIVE.hasFrame || LIVE.inFlight) {
    clearLiveTimer();
    resetLiveFrame("No active encode running");
   }
   LIVE.active = false;
   LIVE.paused = false;
   LIVE.jobId = null;
   LIVE.previewId = null;
   e.layout.hidden = true;
   e.idleCard.hidden = false;
   updatePreflightIdle(e, ov.preflight, ov.active_category);
   e.idleCompareBtn.hidden = !LIVE.hasSavedComparison;
   e.refreshBtn.disabled = true;
   e.compareBtn.hidden = true;
   e.toggleBtn.hidden = true;
   return;
  }

  LIVE.active = true;
  LIVE.paused = Boolean(job.is_paused);
  LIVE.jobId = job.id || null;
  LIVE.previewId = job.preview_id || null;
  e.layout.hidden = false;
  e.idleCard.hidden = true;
  e.refreshBtn.disabled = false;
  e.compareBtn.hidden = false;
  e.toggleBtn.hidden = false;
  e.toggleBtn.textContent = LIVE.paused ? "Resume encode" : "Pause encode";
  e.toggleBtn.className = "btn sm live-preview-control" + (LIVE.paused ? " primary" : "");

  e.stateBadge.textContent = LIVE.paused ? "Paused" : "Encoding";
  e.stateBadge.className = "pill " + (LIVE.paused ? "warn" : "ok");
  e.presetName.textContent = job.name || job.preset || "Active Encode";
  e.presetBadge.textContent = job.preset || "";
  e.presetBadge.hidden = !(job.name && job.preset);
  if (job.codec) {
   e.codecBadge.textContent = job.codec;
   e.codecBadge.hidden = false;
  } else {
   e.codecBadge.hidden = true;
  }

  e.categoryBadge.hidden = job.category !== "nsfw";
  const scan = nsfwScanLabel(job.nsfw_scan);
  e.scanBadge.hidden = !scan;
  if (scan) {
   e.scanBadge.textContent = scan.text;
   e.scanBadge.className = "pill " + scan.style;
  }
  const pctNum = job.progress_pct != null && Number.isFinite(Number(job.progress_pct))
   ? Math.max(0, Math.min(100, Number(job.progress_pct)))
   : null;
  e.pctVal.textContent = pctNum != null ? `${pctNum.toFixed(1)}%` : "—";
  const procStr = job.processed_seconds != null ? fmtDur(job.processed_seconds) : "—";
  const durStr = job.duration_seconds != null ? fmtDur(job.duration_seconds) : "—";
  e.videoTs.textContent = `${procStr} / ${durStr}`;
  e.pbar.setAttribute("aria-valuenow", String(pctNum ?? 0));
  e.pbarFill.setAttribute("width", (pctNum ?? 0).toFixed(1));
  e.pbarFill.setAttribute("class", !LIVE.paused ? "pbar-fill active" : "pbar-fill");

  e.fps.textContent = job.fps != null ? fmtNum(job.fps, "", 1) : "—";
  e.speed.textContent = job.speed || "—";
  e.bitrate.textContent = job.bitrate || "—";
  e.eta.textContent = job.eta_seconds != null ? fmtDur(job.eta_seconds) : "—";
  if (e.quickPct) {
   e.quickPct.textContent = e.pctVal.textContent;
   e.quickSpeed.textContent = e.speed.textContent;
   e.quickEta.textContent = e.eta.textContent;
  }
  paintConfirmedProgress("live:encode", progressIdentity(job), pctNum, !LIVE.paused,
   e.pbar, [e.pctVal, e.quickPct], e.pbarFill);
  if (pctNum == null) e.pbar.removeAttribute("aria-valuenow");
  e.elapsedVal.textContent = fmtDur(job.elapsed_seconds);
  if (job.input_mb) {
   e.sizeVal.textContent = `${fmtNum(job.input_mb, " MiB", 1)} → ${fmtNum(job.est_output_mb, " MiB est.", 1)}`;
   e.sizeRow.hidden = false;
  } else {
   e.sizeRow.hidden = true;
  }

  const jobChanged = !wasActive || prevJobId !== LIVE.jobId || prevPreviewId !== LIVE.previewId;
  if (jobChanged) {
   resetLiveFrame("Loading frame…");
   setLiveBadge("Loading frame…", "info");
   fetchLiveFrame(false);
  } else if (LIVE.paused && !wasPaused) {
   clearLiveTimer();
   if (!LIVE.inFlight && LIVE.errorState !== "retrying") setLiveBadge("Paused", "warn");
  } else if (!LIVE.paused && wasPaused) {
   if (!LIVE.inFlight && LIVE.errorState !== "retrying") setLiveBadge(LIVE.hasFrame ? "Live" : "Loading frame…", LIVE.hasFrame ? "ok" : "info");
   if (shouldAutoRefreshLive()) fetchLiveFrame(false);
  } else {
   if (!LIVE.inFlight && LIVE.errorState !== "retrying" && LIVE.hasFrame) {
    setLiveBadge(LIVE.paused ? "Paused" : "Live", LIVE.paused ? "warn" : "ok");
   }
   scheduleLiveTimer(false);
  }
 }
 function renderLive(ov) {
  updateLive(ov);
 }
 function queuePresetOptions(presets, selected, defaultLabel = "Default") {
  const requested = String(selected || "");
  const available = presets.map(p => String(p));
  const match = requested && available.find(p => p.toLowerCase() === requested.toLowerCase());
  const options = [["", defaultLabel], ...available.map(p => [p, p])];
  const unavailable = Boolean(requested && !match);
  if (unavailable) options.push([requested, `Unavailable preset · ${requested}`]);
  return { options, value: match || requested, unavailable };
 }
 function choices(options, value) {
  const select = el("select");
  for (const [key, label] of options) select.add(new Option(label, key));
  select.value = value ?? "";
  return select;
 }
 async function configureJob(it, d) {
  const dialog = studio("Configure · " + it.name), grid = el("div", "studio-grid");
  const presetState = queuePresetOptions(d.presets || [], it.preset);
  const preset = choices(presetState.options, presetState.value);
  const spoiler = choices([["","Default"],["true","On"],["false","Off"]], it.spoiler);
  const rename = el("input"), target = el("input"), ladder = el("input");
  if (DASHBOARD_PRIVACY.dashboard_hide_filenames) rename.type = "password";
  rename.value = it.rename || ""; target.value = it.target_size || it.target_size_label || "";
  ladder.value = (it.ladder || []).map(n => n + "p").join(",");
  target.placeholder = "150MB"; ladder.placeholder = "720p,480p";
  grid.append(field("Preset",preset),field("Rename",rename),field("Target size",target),field("Ladder",ladder),field("Spoiler",spoiler));
  const tracks = el("section","card","Inspecting tracks…"), maps = {};
  dialog.append(grid,tracks,btn("Save changes", async () => {
   const body = {id:it.id, rename:rename.value, ladder:ladder.value, spoiler:spoiler.value === "" ? null : spoiler.value === "true", ...maps};
   // Keep an unavailable or legacy override intact unless the user explicitly changes it.
   if (preset.value !== presetState.value) body.preset = preset.value;
   if (target.value !== (it.target_size || it.target_size_label || "")) body.target_size = target.value;
   // A queue can advance while this dialog is open. Retry against its current
   // revision only if the same pending job still has the settings we inspected.
   const latest = await req("/api/queue");
   if (!dialog.open) return;
   const current = (latest.items || []).find(item => item.id === it.id);
   if (!current || current.active) throw new Error("This job is no longer pending.");
   const fields = ["name", "preset", "rename", "target_size", "target_size_label", "ladder", "spoiler", "audio_map", "sub_map", "subtitle_mode"];
   if (fields.some(key => JSON.stringify(current[key] ?? null) !== JSON.stringify(it[key] ?? null))) {
    throw new Error("Job settings changed while this dialog was open. Reopen Configure to review them.");
   }
   body.revision = latest.revision;
   await mutate("/api/queue/configure",body,"Job updated");
   dialog.close();
  }, "btn primary"));
  const inspectCtrl = new AbortController();
  const closeInspection = () => inspectCtrl.abort();
  dialog.addEventListener("close", closeInspection, { once: true });
  let timedOut = false, onAbort;
  const stopped = new Promise((_, reject) => {
   onAbort = () => reject(Object.assign(new Error("Inspection interrupted"), { name: "AbortError" }));
   inspectCtrl.signal.addEventListener("abort", onAbort, { once: true });
  });
  const deadline = setTimeout(() => { timedOut = true; inspectCtrl.abort(); }, 30000);
  try {
   const {inspection} = await Promise.race([req("/api/queue/inspect?id=" + encodeURIComponent(it.id), undefined, inspectCtrl.signal), stopped]);
   if (!dialog.open || inspectCtrl.signal.aborted) return;
   tracks.replaceChildren();
   for (const [key,label,streams] of [["audio_map","Audio",inspection.audio],["sub_map","Subtitles",inspection.subtitles]]) {
    if (!streams?.length) continue;
    const boxes = [];
    tracks.append(el("div","card-label",label));
    for (const track of streams) {
     const box = el("input"); box.type = "checkbox"; box.value = track.index;
     box.checked = it[key]?.includes(track.index) ?? true;
     boxes.push(box);
     box.onchange = () => { maps[key] = boxes.filter(b => b.checked).map(b => Number(b.value)); };
     tracks.append(field("#" + track.index + " · " + track.language + " · " + track.codec, box));
    }
    tracks.append(btn("Reset " + label, () => { maps[key] = null; boxes.forEach(b => { b.checked = true; }); }, "btn xs"));
   }
   if (!tracks.childElementCount) tracks.textContent = "Track selection becomes available once the source is downloaded.";
  } catch (_) {
   if (dialog.open) tracks.textContent = timedOut ? "Track inspection timed out. Reopen Configure to retry." : "Track information unavailable.";
  } finally {
   clearTimeout(deadline);
   dialog.removeEventListener("close", closeInspection);
   inspectCtrl.signal.removeEventListener("abort", onAbort);
  }
 }
 let selectedJob = "", selectedMode = "softsub";
 const QUEUE_UPLOAD_STATE = new WeakMap();
 function updateUploadJobs(state, d) {
  state.revision = d.revision;
  const pending = [["", "Select subtitle job"], ...(d.items || []).filter(i => !i.active).map(i => [i.id, i.name])];
  const key = JSON.stringify(pending);
  if (state.optionsKey === key) return;
  const old = state.jobs.value || selectedJob;
  selectedJob = pending.some(([id]) => String(id) === old) ? old : "";
  state.jobs.replaceChildren(...pending.map(([id, name]) => new Option(name, id)));
  state.jobs.value = selectedJob;
  state.optionsKey = key;
 }
 function uploadZone(d, previous) {
  const existing = previous && QUEUE_UPLOAD_STATE.get(previous);
  if (existing) {
   updateUploadJobs(existing, d);
   return previous;
  }
  const zone = el("section", "drop-zone spacer-bot queue-upload-zone");
  const jobs = el("select");
  jobs.setAttribute("aria-label", "Pending job for subtitles");
  const state = { jobs, revision: d.revision, optionsKey: null };
  QUEUE_UPLOAD_STATE.set(zone, state);
  updateUploadJobs(state, d);
  const mode = choices([["softsub", "Soft subtitles"], ["hardsub", "Burn in"]], selectedMode);
  mode.setAttribute("aria-label", "Subtitle mode");
  jobs.onchange = () => { selectedJob = jobs.value; };
  mode.onchange = () => { selectedMode = mode.value; };
  const picker = el("input"); picker.type = "file"; picker.accept = ".srt,.ass,.ssa,.vtt,.torrent";
  picker.setAttribute("aria-label", "Upload a subtitle or torrent file");
  let uploading = false;
  async function upload(file) {
   if (!file || uploading) return;
   if (file.size > 5242880) return toast("Maximum file size is 5 MiB.", "err");
   if (!jobs.value && !/\.torrent$/i.test(file.name)) return toast("Select a pending job first.", "err");
   const body = new FormData();
   body.append("job_id", jobs.value); body.append("mode", mode.value);
   body.append("revision", state.revision); body.append("file", file);
   uploading = true; picker.disabled = true;
   try { await mutate("/api/queue/upload_aux", body, "Upload saved"); }
   catch (e) { toast(e.message, "err"); }
   finally { uploading = false; picker.disabled = false; }
  }
  picker.onchange = () => {
   const file = picker.files[0];
   picker.value = "";
   return upload(file);
  };
  zone.ondragover = e => { e.preventDefault(); zone.classList.add("dragging"); };
  zone.ondragleave = () => zone.classList.remove("dragging");
  zone.ondrop = e => { e.preventDefault(); zone.classList.remove("dragging"); upload(e.dataTransfer.files[0]); };
  zone.append(el("strong", "", "Drop subtitles or a torrent · 5 MiB max"), jobs, mode, picker);
  return zone;
 }
 async function sessions() {
  const data = await req("/api/auth/sessions"), dialog = studio("Dashboard sessions");
  for (const row of data.sessions) {
   const card = el("section","card");
   card.append(el("strong","", (row.is_current ? "This device · " : "") + row.ip), el("p","kpi-meta",row.ua),
    el("p","kpi-meta",fmtTime(row.created_at) + " – " + fmtTime(row.expires_at)),
    btn("Revoke",async () => {
     await req("/api/auth/revoke",{session_id:row.id});
     if (row.is_current) location.replace("/login");
     card.remove();
    },"btn sm danger"));
   dialog.append(card);
  }
  dialog.append(btn("Revoke all sessions",async () => {
   await req("/api/auth/revoke",{all:true}); location.replace("/login");
  },"btn danger"));
 }
 // --- Renderers ---
 function nsfwScanLabel(scan) {
  if (!scan) return null;
  const maximum = scan.mode === "balanced" ? 8 : scan.mode === "thorough" ? 16 : 0;
  const partial = ["flagged", "unavailable"].includes(scan.status) && Number.isInteger(scan.planned) && scan.samples < scan.planned && scan.planned <= maximum;
  const frames = Number.isInteger(scan.samples) && scan.samples > 0 && scan.samples <= 16
   ? partial ? ` · ${scan.samples}/${scan.planned} frames` : ` · ${scan.samples} frame${scan.samples === 1 ? "" : "s"}` : "";
  if (scan.status === "flagged") return {text: "NSFW visual flag" + frames, style: "crit"};
  if (scan.status === "no_flag") return {text: "NSFW scan: no flag" + frames, style: "info"};
  if (scan.status === "metadata_flag") return {text: "NSFW metadata flag · visual not run", style: "crit"};
  const reasons = {memory:"low RAM",busy:"busy",cooldown:"retry cooldown",source:"source unavailable",
   runtime:"model runtime",allocation:"allocation limit",unsupported:"unsupported",incomplete:"incomplete",no_frames:"no usable frames",invalid:"invalid result"};
  if (scan.status === "skipped" || scan.status === "unavailable") {
   const title = scan.status === "skipped" ? "NSFW scan skipped" : "NSFW scan unavailable";
   return {text:title + (reasons[scan.reason] ? " · " + reasons[scan.reason] : "") + frames,style:"warn"};
  }
  return null;
 }
 function liveCard(job, previous = null) {
  const card = el("section", "card live-job spacer-bot");
  const head = el("div", "card-label");
  const knownProgress = job.progress_pct != null && Number.isFinite(Number(job.progress_pct));
  const waiting = !knownProgress && job.transfer_state === "waiting";
  const stale = !knownProgress && job.transfer_state === "stale";
  const pctLabel = el("span", job.is_paused || stale ? "pill warn" : waiting ? "pill info" : "pill ok", job.is_paused ? "Paused" : knownProgress ? (job.progress_estimated ? "≈" : "") + fmtNum(job.progress_pct, "%", 1) : stale ? "No recent update" : waiting ? "Waiting" : "Active");
  head.append(el("span", "", "Active Job · " + titleCase(job.stage)), pctLabel);
  const metrics = el("div", "cell-sub");
  if (job.category === "nsfw") metrics.append(el("span", "pill crit", "🔞 NSFW"));
  const scan = nsfwScanLabel(job.nsfw_scan);
  if (scan) metrics.append(el("span", "pill " + scan.style, scan.text));
  for (const metric of [job.preset, job.fps != null && fmtNum(job.fps, " FPS", 1), job.speed, job.bitrate, job.eta_seconds != null && (job.progress_estimated ? "Est. ETA " : "ETA ") + fmtDur(job.eta_seconds), fmtDur(job.elapsed_seconds) + " elapsed"]) {
   if (metric) metrics.append(el("span", "pill num", metric));
  }
  const actions = previous?.lastElementChild || el("div", "cell-actions");
  if (!previous && job.stage === "encode") {
   const action = job.is_paused ? "resume" : "pause";
   actions.append(
    btn("Open Live Preview", () => go("live"), "btn sm"),
    btn(titleCase(action) + " encode", () => mutate("/api/encode/" + action, { id: job.id }), "btn sm primary")
   );
  }
  for (const requeue of previous || job.can_cancel === false ? [] : [false, true]) {
   const label = requeue ? "Cancel & requeue" : "Cancel job";
   actions.append(btn(label, async () => {
    if (await confirmDialog({ title: label + "?", body: requeue ? "The active job will move to the end of the queue." : "The active job will be removed from the queue.", confirmText: label, danger: true })) {
     await mutate("/api/encode/cancel", { id: job.id, confirm: true, requeue }, requeue ? "Job requeued" : "Job cancelled");
    }
   }, requeue ? "btn sm" : "btn sm danger"));
  }
  card.append(head);
  const jobName = job.name || job.display_name;
  if (jobName) card.append(el("div", "stage-file", jobName));
  if (job.stage === "download") {
   const current = job.current_bytes, total = job.total_bytes;
   const knownTotal = Number.isFinite(total) && total > 0;
   if (Number.isFinite(current) && current >= 0) {
    const sizes = el("div", "stage-transfer num");
    sizes.append(el("strong", "", knownTotal ? `${fmtBytes(current)} of ${fmtBytes(total)}` : `${fmtBytes(current)} downloaded`));
    if (!knownTotal) sizes.append(el("span", "stage-idle", "Total size unknown"));
    card.append(sizes);
   } else if (knownTotal) {
    const sizes = el("div", "stage-transfer num");
    sizes.append(el("strong", "", `Total ${fmtBytes(total)}`));
    card.append(sizes);
   }
  }
  if (knownProgress || job.is_paused) {
   const bar = svgBar(job.progress_pct, !job.is_paused);
   card.append(bar);
   paintConfirmedProgress("overview:active", progressIdentity(job), knownProgress ? job.progress_pct : null, !job.is_paused,
    bar, job.is_paused ? [] : [pctLabel], null, Boolean(job.progress_estimated));
   if (!knownProgress) bar.removeAttribute("aria-valuenow");
  } else {
   stopProgressMotion("overview:active");
   const moving = el("progress", "stage-unknown-progress");
   moving.max = 100;
   moving.setAttribute("aria-label", `${job.stage} progress unknown`);
   card.append(moving);
  }
  card.append(metrics);
  if (job.input_mb) card.append(el("div", "kpi-meta", fmtNum(job.input_mb, " MiB input", 1) + " → " + fmtNum(job.est_output_mb, " MiB estimated", 1)));
  if (previous) {
   // Preserve the existing action panel and its focus/busy state; only
   // replace the changing telemetry nodes before it.
   for (const child of Array.from(previous.children)) if (child !== actions) child.remove();
   for (const child of Array.from(card.children)) previous.insertBefore(child, actions);
   return previous;
  }
  card.append(actions);
  return card;
 }

 function field(label, input) {
  const box = el("label", "field");
  box.append(el("span", "kpi-meta", label), input);
  return box;
 }
 function restoreCard() {
  const card = el("section", "card spacer-bot"), picker = el("input"), mode = el("select");
  picker.type = "file"; picker.accept = ".json,.json.gz";
  mode.add(new Option("Merge", "merge")); mode.add(new Option("Replace", "replace"));
  const grid = el("div", "form-grid");
  grid.append(field("Backup · up to 8 MiB", picker), field("Mode", mode));
  card.append(el("h2", "", "Restore Backup"), grid, btn("Dry-Run Preview", async () => {
   const file = picker.files[0], selected = mode.value;
   if (!file) throw new Error("Choose a JSON or gzip backup.");
   const send = (preview) => {
    const form = new FormData();
    form.set("file", file); form.set("mode", selected);
    form.set("dry_run", String(preview)); form.set("confirm", String(!preview));
    return req("/api/backup/restore", form);
   };
   const { preview } = await send(true);
   const warnings = Array.isArray(preview.warnings) ? preview.warnings : [];
   const counts = Object.entries(preview)
    .filter(([key]) => key !== "warnings")
    .map(([key, row]) => titleCase(key) + " · " + row.added + " new, " + row.replaced + " replaced, " + row.skipped + " skipped, " + row.removed + " removed")
    .join("\n");
   const body = warnings.length
    ? counts + "\n\nWarnings:\n" + warnings.map((w) => "• " + w).join("\n")
    : counts;
   if (await confirmDialog({ title: "Restore preview · " + selected, body, confirmText: "Confirm Restore", danger: true })) {
    const { summary } = await send(false);
    const count = summary.warnings?.length || 0;
    toast("Restore complete · " + summary.queue_total + " queued" +
      (count ? " · " + count + " missing or unsafe subtitles removed" : ""), count ? "warn" : "ok");
    await refresh();
   }
  }, "btn primary"));
  return card;
 }

 function webhookCard(data) {
  const card = el("section", "card spacer-bot");
  card.append(el("h2", "", "Webhooks"));
  const name = el("input"), url = el("input"), secret = el("input"), format = el("select");
  url.type = "url"; url.placeholder = "https://…"; secret.type = "password"; secret.autocomplete = "new-password";
  const inputs = el("div", "form-grid"), flags = el("div", "toolbar");
  for (const fmt of data.formats) format.add(new Option(titleCase(fmt), fmt));
  format.value = "json";
  inputs.append(field("Name", name), field("Endpoint", url), field("Format", format), field("JSON signing secret (optional)", secret));
  const checks = data.events.map((event) => {
   const cb = el("input"), label = el("label", "event-check");
   cb.type = "checkbox"; cb.checked = true; cb.value = event;
   label.append(cb, titleCase(event)); flags.append(label); return cb;
  });
  const save = btn("Save webhook", async () => {
   const payload = { name: name.value.trim(), format: format.value, events: checks.filter(c => c.checked).map(c => c.value) };
   if (url.value) payload.url = url.value.trim();
   if (secret.value) payload.secret = secret.value;
   await mutate("/api/webhooks/save", payload, "Webhook saved");
  }, "btn sm primary");
  for (const h of data.items) {
   const row = el("div", "toolbar hook-row"), info = el("div", "grow");
   info.append(el("strong", "", h.name), el("div", "kpi-meta", [h.format, h.url, h.secret && "Signed", h.enabled ? "Enabled" : "Disabled"].filter(Boolean).join(" · ")));
   const key = { name: h.name };
   row.append(info, btn("Edit", () => {
    name.value = h.name; url.value = ""; url.placeholder = h.url; format.value = h.format;
    secret.value = ""; secret.placeholder = h.secret ? "Keep saved secret" : "";
    for (const cb of checks) cb.checked = h.events.includes(cb.value);
    name.focus();
   }, "btn sm"),
   btn(h.enabled ? "Disable" : "Enable", () => mutate("/api/webhooks/save", { ...key, enabled: !h.enabled }), "btn sm"),
   btn("Test", () => mutate("/api/webhooks/test", key, "Test queued"), "btn sm"),
   btn("Delete", async () => {
    if (await confirmDialog({ title: "Delete webhook?", body: h.name, confirmText: "Delete", danger: true })) await mutate("/api/webhooks/delete", key);
   }, "btn sm danger"));
   card.append(row);
  }
  card.append(inputs, flags, save);
  return card;
 }

 function analyticsCard(data) {
  const card = el("section", "card spacer-bot"), pills = el("div", "toolbar");
  card.append(el("h2", "", "Preset efficiency"));
  for (const [cat, value] of Object.entries(data.categories)) {
   if (value.best_preset) pills.append(el("span", "pill info", titleCase(cat) + " · " + value.best_preset));
  }
  const trends = el("div", "form-grid");
  for (const [period, value] of Object.entries(data.trends)) {
   const panel = el("div");
   const peak = Math.max(1, ...value.daily.map(d => d.jobs));
   const measured = Number.isInteger(value.measured_size_jobs) ? value.measured_size_jobs : null;
   const saved = value.saved_bytes;
   const storage = measured === 0 || !Number.isFinite(saved) ? "Size savings unknown"
    : saved === 0 ? "No net size change"
    : fmtNum(Math.abs(saved) / 1e9, saved < 0 ? " GB growth" : " GB saved");
   const coverage = measured == null ? "" : ` · ${measured}/${value.jobs} size samples`;
   panel.append(el("strong", "", period + " · " + value.jobs + " jobs · " + storage + coverage),
    svgSpark(value.daily.map(d => 100 * d.jobs / peak), 0), el("div", "kpi-meta", "Jobs per day"));
   trends.append(panel);
  }
  card.append(trends, pills, el("p", "kpi-meta", "Savings coverage: samples / completed jobs. GB uses only jobs with both recorded file sizes."));
  for (const [label, rows] of [["Preset", data.presets], ["Codec", data.codecs]]) {
   if (!rows.length) continue;
   const table = makeTable([label, "Jobs", "Saved", "GB", "Speed", "SSIM", "Success", "Quarantined", "Score"], rows.map(r => {
    const tr = el("tr");
    const withCoverage = (amount, samples) => Number.isInteger(samples) && Number.isInteger(r.completed)
     ? `${amount} (${samples}/${r.completed})` : amount;
    for (const cell of [r.name, r.jobs, withCoverage(fmtNum(r.avg_saved_pct, "%", 1), r.savings_samples), withCoverage(fmtNum(r.saved_gb), r.measured_size_jobs), fmtNum(r.avg_speed, "×"), fmtNum(r.avg_ssim, "", 3), fmtNum(r.success_rate, "%", 1), fmtNum(r.quarantine_rate, "%", 1), fmtNum(r.efficiency, "", 1)]) tr.append(el("td", "num", cell));
    return tr;
   }));
   table.dataset.analyticsTable = label;
   card.append(table);
  }
  return card;
 }

 function renderOverview(d) {
  const ramPct = Number(d.memory?.pct || 0);
  S.ramRing.push(ramPct);
  if (S.ramRing.length > 30) S.ramRing.shift();
  updateChrome(d);
  const actions = $("view-actions");
  // SSE updates metrics, not the controls currently in use.
  if (!actions.querySelector(".overview-poll-select")) {
   const pSel = el("select", "overview-poll-select");
   pSel.setAttribute("aria-label", "Auto-refresh interval");
   for (const [v, l] of [[3000, "Auto: 3s"], [5000, "Auto: 5s"], [15000, "Auto: 15s"], [0, "Auto: Off"]]) {
    const o = new Option(l, String(v)); o.selected = S.pollMs === v; pSel.add(o);
   }
   pSel.addEventListener("change", () => {
    S.pollMs = Number(pSel.value);
    S.backoffMs = S.pollMs || 5000;
    try { localStorage.setItem("enc_poll_ms", String(S.pollMs)); } catch (_) {}
    schedulePoll();
   });
   actions.replaceChildren(
    btn("Pause", () => mutate("/api/queue/pause", {}, "Queue paused"), "btn sm"),
    btn("Resume", () => mutate("/api/queue/resume", {}, "Queue resumed"), "btn sm primary"),
    btn("Drain", () => mutate("/api/queue/drain", {}, "Draining after active job"), "btn sm warn"),
    btn("Compare frames", compareFrames, "btn sm"),
    btn("Refresh", refresh, "btn sm ghost"),
    pSel
   );
  }
  const kpi = el("section", "kpi-grid");
  const mCard = el("article", "card");
  const mHead = el("div", "card-label"); mHead.append(el("span", "", "Container Memory"), el("span", "pill", d.memory?.source || "ram"));
  const mBody = el("div", "kpi-body"), mTxt = el("div");
  mTxt.append(el("div", "kpi-val num", fmtBytes(d.memory?.used_bytes)), el("div", "kpi-meta num", `of ${fmtBytes(d.memory?.limit_bytes)} · ${fmtBytes(d.memory?.free_bytes)} free`));
  mBody.append(svgGauge(ramPct), mTxt);
  mCard.append(mHead, mBody, svgSpark(S.ramRing, ramPct));
  const dPct = Number(d.disk?.pct ?? (d.disk?.limit_bytes ? (100 * d.disk.used_bytes) / d.disk.limit_bytes : 0));
  const dFree = d.disk?.free_bytes ?? Math.max(0, (d.disk?.limit_bytes || 0) - (d.disk?.used_bytes || 0));
  const dCard = el("article", "card");
  const separateVolumes = Array.isArray(d.disk?.volumes) ? d.disk.volumes : [];
  dCard.append(el("div", "card-label", separateVolumes.length ? "Disk Space · App" : "Disk Space"));
  const dBody = el("div", "kpi-body"), dTxt = el("div");
  dTxt.append(el("div", "kpi-val num", fmtBytes(dFree) + " free"), el("div", "kpi-meta num", `${fmtBytes(d.disk?.used_bytes)} / ${fmtBytes(d.disk?.limit_bytes)}`));
  dBody.append(svgGauge(dPct), dTxt);
  dCard.append(dBody);
  for (const volume of separateVolumes) {
   dCard.append(el("div", "kpi-meta num",
    `${volume.name}: ${fmtBytes(volume.free_bytes)} free / ${fmtBytes(volume.limit_bytes)}`));
  }
  const qCard = el("article", "card"), qHead = el("div", "card-label");
  qHead.append(el("span", "", "Queue"), el("span", "pill " + (d.draining || d.paused ? "warn" : "ok"), d.draining ? "Draining" : d.paused ? "Paused" : "Running"));
  qCard.append(qHead, el("div", "kpi-val num", `${d.queue_length} job${d.queue_length === 1 ? "" : "s"}`), el("div", "kpi-meta", `Preset: ${d.active_preset?.name || "Custom"}`), el("div", "kpi-meta mono", d.active_preset?.summary || ""));
  kpi.append(mCard, dCard, qCard, renderTodayOutput(d.today || {}));
  const root = $("view-root");
  const oldStrip = Array.from(root.children).find(node => node.id === "overview-health-strip");
  const strip = oldStrip || el("div", "health-strip");
  if (!oldStrip) {
   strip.id = "overview-health-strip";
   const qJ = el("button"); qJ.type = "button"; qJ.addEventListener("click", () => go("quarantine"));
   const eJ = el("button"); eJ.type = "button"; eJ.addEventListener("click", () => go("ops"));
   const uptime = el("span", "pill num spacer");
   uptime.id = "overview-uptime";
   strip.append(qJ, eJ, uptime);
  }
  const [qJ, eJ, uptime, nsfw] = Array.from(strip.children);
  qJ.className = "pill pill-btn " + (d.quarantine_count ? "warn" : "ok");
  qJ.textContent = `Quarantine: ${d.quarantine_count || 0}`;
  eJ.className = "pill pill-btn " + (d.error_ring_count ? "crit" : "ok");
  eJ.textContent = `Error Ring: ${d.error_ring_count || 0}`;
  uptime.textContent = `Uptime ${fmtDur(d.uptime_seconds)}`;
  if (d.active_category === "nsfw" && !d.active_job?.category) {
   if (!nsfw) strip.append(el("span", "pill crit", "🔞 NSFW · Active job"));
  } else if (nsfw) nsfw.remove();
  const stHead = el("div", "section-head"); stHead.append(el("h2", "", "Active Pipeline"));
  const ready = d.prefetch_ready;
  if (Number.isInteger(ready?.count) && ready.count > 0 && Number.isFinite(ready.bytes) && ready.bytes > 0) {
   stHead.append(el("span", "pill ok num", `Cache ready: ${ready.count} · ${fmtBytes(ready.bytes)}`));
  }
  const stages = el("section", "stage-grid");
  for (const [k, n, label] of [["download", "01", "Download"], ["encode", "02", "Encode"], ["upload", "03", "Upload"]]) {
   stages.append(renderPipelineStage(k, n, label, d.stages?.[k]));
  }
  const chHead = el("div", "section-head"); chHead.append(el("h2", "", "14-Day Compression Savings (GB)"));
  const chCard = el("section", "card"); chCard.append(svgDailyChart(d.daily));
  const preflight = renderPreflightStatus(d.preflight);
  const job = d.active_job;
  const actionKey = job?.id == null ? null : JSON.stringify([job.id, job.stage, Boolean(job.is_paused), job.can_cancel !== false]);
  const prior = root.firstElementChild;
  const keepActive = actionKey !== null && prior?.getAttribute("data-overview-action-key") === actionKey;
  const activeCard = job ? liveCard(job, keepActive ? prior : null) : null;
  if (!job) stopProgressMotion("overview:active");
  if (activeCard && actionKey !== null) activeCard.setAttribute("data-overview-action-key", actionKey);
  const desired = [...(activeCard ? [activeCard] : []), kpi, strip, stHead, ...(preflight ? [preflight] : []), stages, chHead, chCard];
  // Remove obsolete telemetry, then insert new siblings around retained
  // controls instead of detaching the active card or health navigation.
  const keep = new Set(desired);
  for (const child of Array.from(root.children)) if (!keep.has(child)) child.remove();
  desired.forEach((child, index) => {
   const current = root.children[index];
   if (current === child) return;
   if (current) root.insertBefore(child, current);
   else root.append(child);
  });
 }
 function updatePreflightIdle(els, scan, category) {
  const running = scan?.kind === "nsfw_visual" || scan?.kind === "visual_scan";
  els.idleBadge.textContent = running ? "Preflight" : "Idle";
  els.idleBadge.className = running ? "pill info" : "pill";
  els.idleTitle.textContent = running ? (scan.kind === "visual_scan" ? "Visual preflight in progress" : "Visual NSFW scan in progress") : "No active encode running";
  const count = Number.isInteger(scan?.samples) && scan.samples > 0 ? ` up to ${scan.samples} frames` : " sampled frames";
  els.idleText.textContent = running
   ? `Checking${count} before encoding. Live frames appear when the encode starts.`
   : "Live frames appear automatically when an encode job starts. Downloads and uploads are tracked on Overview.";
  if (category === "nsfw" && !running) {
   els.idleBadge.textContent = "🔞 NSFW";
   els.idleBadge.className = "pill crit";
  }
 }
 function renderPreflightStatus(scan) {
  if (!["nsfw_visual", "visual_scan"].includes(scan?.kind)) return null;
  const card = el("section", "health-strip");
  card.setAttribute("role", "status");
  const label = scan.mode === "thorough" ? "Thorough" : "Balanced";
  const limit = Number.isInteger(scan.samples) && scan.samples > 0 ? ` · up to ${scan.samples} frames` : "";
  card.append(el("span", "pill info", scan.kind === "visual_scan" ? "Visual preflight" : "NSFW visual scan"), el("span", "kpi-meta", scan.kind === "visual_scan" ? `Before encoding${limit}` : `Before encoding · ${label}${limit}`));
  return card;
 }
 function renderTodayOutput(today = {}) {
  const card = el("article", "card"), head = el("div", "card-label");
  head.append(el("span", "", "Today's Output"), el("span", "pill info num", `${today.jobs || 0} done`));
  const delta = today.saved_bytes;
  const pct = Number.isFinite(today.avg_savings_pct) ? ` (${Math.abs(today.avg_savings_pct).toFixed(1)}%)` : "";
  let detail = "Waiting for completed jobs";
  if (Number.isFinite(delta)) {
   if (delta > 0) detail = `Saved ${fmtBytes(delta)}${pct}`;
   else if (delta < 0) detail = `Output grew by ${fmtBytes(-delta)}${pct}`;
   else if (today.jobs) detail = "No size change";
  }
  card.append(head, el("div", "kpi-val num", fmtBytes(today.output_bytes)),
   el("div", "kpi-meta num", detail));
  return card;
 }
 function renderPipelineStage(kind, number, label, stage) {
  const card = el("article", "card stage-card"), top = el("div", "card-label");
  card.setAttribute("data-stage", kind);
  const isDownload = kind === "download";
  const isUpload = kind === "upload";
  const isPrefetch = isDownload && stage?.transfer_kind === "prefetch";
  const pct = stage?.progress;
  const knownProgress = pct != null && Number.isFinite(Number(pct));
  const waiting = !knownProgress && stage?.transfer_state === "waiting";
  const stale = !knownProgress && stage?.transfer_state === "stale";
  const paused = Boolean(stage?.is_paused);
  const pctLabel = el("span", "pill " + (paused || stale ? "warn" : waiting ? "info" : stage ? "ok" : ""), stage ? (paused ? "Paused" : knownProgress ? `${stage.progress_estimated ? "≈" : ""}${Number(pct).toFixed(1)}%` : stale ? "No recent update" : waiting ? "Waiting" : "Active") : "Idle");
  top.append(el("span", "", `${number} · ${isPrefetch ? "Prefetch" : label}`), pctLabel);
  card.append(top);
  if (!stage) {
   stopProgressMotion("overview:" + kind);
   card.append(el("div", "stage-file stage-idle", "No active task"), svgBar(0, false),
    el("div", "stage-foot", "Waiting for next item"));
   return card;
  }
  const stageName = kind === "encode" ? stage.name : stage.display_name;
  if (stageName) card.append(el("div", "stage-file", stageName));
  const scan = nsfwScanLabel(stage.nsfw_scan);
  if (stage.preset || stage.codec || stage.category === "nsfw" || scan) {
   const badges = el("div", "stage-badges");
   if (stage.preset) badges.append(el("span", "pill info", stage.preset));
   if (stage.codec) badges.append(el("span", "pill mono", stage.codec));
   if (stage.category === "nsfw") badges.append(el("span", "pill crit", "🔞 NSFW"));
   if (scan) badges.append(el("span", "pill " + scan.style, scan.text));
   card.append(badges);
  }
  if (isDownload || isUpload) {
   const current = stage.current_bytes, total = stage.total_bytes;
   if (Number.isFinite(current) && current >= 0) {
    const knownTotal = Number.isFinite(total) && total > 0;
    const sizes = el("div", "stage-transfer num");
    sizes.append(el("strong", "", knownTotal ? `${fmtBytes(current)} of ${fmtBytes(total)}` : `${fmtBytes(current)} ${isUpload ? "uploaded" : "downloaded"}`));
    if (!knownTotal) sizes.append(el("span", "stage-idle", "Total size unknown"));
    card.append(sizes);
   } else if (Number.isFinite(total) && total > 0) {
    const sizes = el("div", "stage-transfer num");
    sizes.append(el("strong", "", `Total ${fmtBytes(total)}`));
    card.append(sizes);
   }
  }
  if (knownProgress) {
   const bar = svgBar(pct, !paused);
   card.append(bar);
   paintConfirmedProgress("overview:" + kind, progressIdentity(stage), pct, !paused, bar, paused ? [] : [pctLabel], null, Boolean(stage.progress_estimated));
  } else {
   stopProgressMotion("overview:" + kind);
   const moving = el("progress", "stage-unknown-progress");
   moving.max = 100;
   moving.setAttribute("aria-label", isPrefetch ? "Prefetch progress unknown" : `${label} progress unknown`);
   card.append(moving);
  }
  const foot = el("div", "stage-foot num");
  const fragText = Number.isFinite(stage.fragment_index) && Number.isFinite(stage.fragment_count) && stage.fragment_count > 0 ? ` · Frag ${stage.fragment_index}/${stage.fragment_count}` : "";
  foot.append(el("span", "", (stage.speed ? `Speed ${stage.speed}` : stale ? "No recent progress" : waiting ? "Waiting for progress" : "Active") + fragText),
   el("span", "", stage.eta != null ? `${stage.progress_estimated ? "Est. ETA" : "ETA"} ${fmtDur(stage.eta)}` : "ETA —"));
  card.append(foot);
  return card;
 }
 function queueViewport(scroller) {
  if (!scroller) return null;
  const viewportTop = Math.max(0, document.querySelector(".mobile-bar")?.getBoundingClientRect().bottom || 0);
  const rect = scroller.getBoundingClientRect();
  const rows = scroller.querySelector("tbody")?.rows || [];
  let anchor = null;
  if (rect.top <= viewportTop && rect.bottom > viewportTop) {
   // Rows are ordered vertically; locate the first one below the sticky header.
   let lo = 0, hi = rows.length;
   while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (rows[mid].getBoundingClientRect().bottom <= viewportTop) lo = mid + 1;
    else hi = mid;
   }
   if (rows[lo]?.dataset.queueJob) {
    anchor = {
     id: rows[lo].dataset.queueJob, top: rows[lo].getBoundingClientRect().top,
     // Keep the old order so a completed/deleted anchor can be replaced by
     // the closest surviving neighbor, even when many rows above it vanish.
     index: lo, ids: Array.from(rows, row => row.dataset.queueJob),
    };
   }
  }
  return { left: scroller.scrollLeft, top: window.scrollY, anchor };
 }
 function restoreQueueViewport(host, viewport) {
  if (!viewport) return;
  const scroller = host.querySelector(".queue-table");
  if (!scroller) return;
  scroller.scrollLeft = viewport.left;
  let top = viewport.top;
  if (viewport.anchor) {
   const { id, index, ids } = viewport.anchor;
   const rows = Array.from(scroller.querySelector("tbody")?.rows || []);
   let row = rows.find(r => r.dataset.queueJob === id);
   if (!row) {
    const byId = new Map(rows.filter(r => r.dataset.queueJob).map(r => [r.dataset.queueJob, r]));
    // Prefer the next job the reader would have encountered. If the end of
    // the queue was removed, fall back to the nearest preceding survivor.
    for (let i = index + 1; !row && i < ids.length; i++) row = byId.get(ids[i]);
    for (let i = index - 1; !row && i >= 0; i--) row = byId.get(ids[i]);
   }
   if (row) top = window.scrollY + row.getBoundingClientRect().top - viewport.anchor.top;
  }
  if (Math.abs(window.scrollY - top) > 0.5) window.scrollTo({ left: window.scrollX, top, behavior: "instant" });
 }
 const QUEUE_TABLE_DATA = new WeakMap();
 const QUEUE_TOOLBARS = new WeakMap();
 const QUEUE_HEADER_ACTIONS = new WeakMap();
 const QUEUE_ADD_FORMS = new WeakMap();
 const QUEUE_STAGE_LABELS = {
  reserved: "Reserved", download: "Downloading", encode: "Encoding", delivery: "Delivering",
  delivery_pending: "Awaiting delivery", queued: "Queued", active: "Active"
 };
 const queueStage = it => Object.hasOwn(QUEUE_STAGE_LABELS, it.stage) ? it.stage : it.active ? "active" : "queued";
 let latestQueueData;
 function applyQueueLayout(scroller) {
  if (!scroller) return;
  const cards = S.qLayout === "cards" ||
   (S.qLayout === "auto" && window.matchMedia?.("(max-width: 680px)").matches);
  scroller.dataset.queueLayout = cards ? "cards" : "table";
 }
 function renderQueue(d) {
  latestQueueData = d;
  const root = $("view-root");
  const previousHost = root.querySelector(":scope > .queue-table-host");
  const viewport = queueViewport(previousHost?.querySelector(".queue-table"));
  const host = previousHost || el("div", "queue-table-host");
  const items = d.items || [], presets = d.presets || [];
  const idleN = items.filter((i) => !i.active).length;
  let header = QUEUE_HEADER_ACTIONS.get(host);
  if (!header) {
   header = { data: d, idleN };
   header.add = btn("Add Job", () => {
    if (S.qAddBusy) return;
    S.qAddOpen = !S.qAddOpen; renderQueue(header.data); schedulePoll();
   }, "btn sm primary", () => Boolean(S.qAddBusy));
   header.sort = btn("Sort Episodes", () => mutate("/api/queue/sort", { mode: "natural", revision: header.data.revision }, "Episodes sorted"), "btn sm", () => false);
   header.clear = btn("Clear Idle", async () => {
    // Freeze the confirmed queue revision/count at click time. A refresh
    // during confirmation must not expand the action to newly added jobs.
    const snapshot = header.data, count = header.idleN;
    if (!count || !(await confirmDialog({ title: "Clear idle queue?", body: `Remove ${count} idle job(s) from the entire queue, regardless of filters? Protected jobs remain untouched.`, confirmText: "Clear idle", danger: true }))) return;
    const res = await mutate("/api/queue/clear_idle", { revision: snapshot.revision, confirm: true });
    toast(`Removed ${res.removed ?? 0} idle job(s)`, "ok");
   }, "btn sm danger", () => !header.idleN);
   QUEUE_HEADER_ACTIONS.set(host, header);
  }
  header.data = d;
  header.idleN = idleN;
  const { add: addToggle, sort: sortBtn, clear: clearBtn } = header;
  addToggle.textContent = S.qAddOpen ? "Hide Add Job" : "Add Job";
  clearBtn.textContent = `Clear Idle (${idleN})`;
  // Native taps and focus survive polling; do not enable a pending action.
  addToggle.disabled = Boolean(S.qAddBusy) || addToggle.dataset.queueBusy === "true";
  sortBtn.disabled = sortBtn.dataset.queueBusy === "true";
  clearBtn.disabled = !idleN || clearBtn.dataset.queueBusy === "true";
  const actionRoot = $("view-actions");
  if ([addToggle, sortBtn, clearBtn].some(node => node.parentNode !== actionRoot)) {
   actionRoot.replaceChildren(addToggle, sortBtn, clearBtn);
  }
  const activeEl = document.activeElement;
  const activeRole = activeEl?.dataset?.role;
  const wasFocused = ["q-url", "q-rename", "q-ladder", "q-target", "q-preset", "q-extractor", "q-limit"].includes(activeRole);
  const selection = wasFocused && typeof activeEl.selectionStart === "number"
   ? [activeEl.selectionStart, activeEl.selectionEnd ?? activeEl.selectionStart, activeEl.selectionDirection || "none"]
   : null;
  const nodes = [];
  const addForm = QUEUE_ADD_FORMS.get(host);
  const addFormKey = JSON.stringify([presets, Boolean(S.qAddBusy)]);
  if (S.qAddOpen && addForm?.draft === S.qDraft && addForm.key === addFormKey) {
   // Tab-return/queue refreshes must not dismiss mobile selectors or input
   // composition. Only rebuild when the draft, preset catalog, or busy state changes.
   nodes.push(addForm.node);
  } else if (S.qAddOpen) {
   const fc = el("section", "card spacer-bot");
   fc.append(el("div", "card-label", "Enqueue Media, Playlist, or Profile URL"));
   const uIn = el("input"); uIn.type = "url"; uIn.dataset.role = "q-url"; uIn.placeholder = "https://cdn.example.com/media/episode01.mkv"; uIn.value = S.qDraft.url;
   const rIn = el("input"); rIn.type = DASHBOARD_PRIVACY.dashboard_hide_filenames ? "password" : "text"; rIn.dataset.role = "q-rename"; rIn.placeholder = "Optional custom filename (e.g. Episode_01.mkv)"; rIn.value = S.qDraft.rename;
   const pSel = el("select"); pSel.dataset.role = "q-preset"; pSel.setAttribute("aria-label", "Preset override");
   const presetState = queuePresetOptions(presets, S.qDraft.preset, "Default active preset");
   for (const [value, label] of presetState.options) pSel.add(new Option(label, value));
   pSel.value = presetState.value;
   rIn.addEventListener("input", () => { S.qDraft.rename = rIn.value; });
   pSel.addEventListener("change", () => { S.qDraft.preset = pSel.value; });
   const f1 = el("div", "field"); f1.append(el("label", "", "Media / Playlist / Profile URL (http/https)"), uIn);
   const gr = el("div", "form-grid");
   const f2 = el("div", "field"); f2.append(el("label", "", "Preset (optional)"), pSel);
   const f3 = el("div", "field"); f3.append(el("label", "", "Rename (optional)"), rIn);
   const ladder = el("input"), target = el("input"), extractor = el("select"), limitIn = el("input"), probe = el("div", "probe-result");
   ladder.dataset.role = "q-ladder"; target.dataset.role = "q-target"; extractor.dataset.role = "q-extractor"; limitIn.dataset.role = "q-limit";
   ladder.placeholder = "720p,480p"; target.placeholder = "150MB";
   limitIn.type = "number"; limitIn.min = "1"; limitIn.max = "500"; limitIn.placeholder = "50 (playlists/profiles)";
   limitIn.value = S.qDraft.limit || "";
   limitIn.addEventListener("input", () => { S.qDraft.limit = limitIn.value; });
   extractor.add(new Option("Direct URL", ""));
   extractor.add(new Option("yt-dlp · Best (uncapped)", "best"));
   for (const height of [2160, 1440, 1080, 720, 480, 360]) extractor.add(new Option("yt-dlp · up to " + height + "p", String(height)));
   extractor.value = S.qDraft.quality || "";
   extractor.onchange = () => { S.qDraft.quality = extractor.value; };
   for (const [input, key] of [[ladder, "ladder"], [target, "target_size"]]) {
    input.value = S.qDraft[key] || "";
    input.oninput = () => { S.qDraft[key] = input.value; };
   }
   gr.append(f2, f3, field("Resolution ladder", ladder), field("Target size", target), field("Download method", extractor), field("Item limit (yt-dlp)", limitIn));
   const fa = el("div", "toolbar");
   // Queue can refresh when returning to the tab, even with Add Job open.
   // Keep the metadata request/result on its draft rather than on a detached form.
   const paintProbe = (panel, button) => {
    if (!panel || !button) return;
    const state = S.qDraft.probe;
    const r = state?.inspection;
    const c = state?.collection;
    const pending = Boolean(state && !r && !c);
    button.disabled = Boolean(S.qAddBusy || pending);
    button.textContent = pending ? "Probing…" : "Probe First";
    panel.replaceChildren();
    if (pending) panel.append(el("div", "kpi-meta", "Inspecting media…"));
    if (c) {
     const kindLbl = c.kind === "profile" ? "Profile / Channel" : c.kind === "playlist" ? "Playlist" : "Single video";
     const truncNote = c.truncated ? " (limit reached)" : "";
     panel.append(
      el("strong", "", [kindLbl, c.title || c.extractor || "Collection"].filter(Boolean).join(" · ")),
      el("div", "", `Discovered ${c.total_discovered}${truncNote} · ${c.new_count} new · ${c.duplicate_count} duplicate(s) skipped`),
     );
     if (Array.isArray(c.sample) && c.sample.length) {
      panel.append(el("div", "kpi-meta", "Next up · " + c.sample.slice(0, 3).map(s => s.title).join(" · ")));
     }
     return;
    }
    if (!r) return;
    const v = r.video, rec = r.recommendation;
    panel.append(el("strong", "", [v.resolution, v.codec, v.hdr_label, fmtDur(r.duration)].join(" · ")),
     el("div", "", "Audio · " + (r.audio.map(a => [a.language, a.codec, a.channels + "ch"].join(" ")).join(", ") || "None")),
     el("div", "", "Subtitles · " + (r.subtitles.map(s => s.language + " " + s.codec).join(", ") || "None") + " · " + r.chapters.count + " chapters"),
     el("div", "kpi-meta", "Recommended · " + rec.preset + " · " + rec.reason));
   };
   const updateMountedProbe = () => {
    if (S.view === "queue" && S.qAddOpen) {
     paintProbe(root.querySelector(".probe-result"), root.querySelector('[data-role="q-probe"]'));
    }
   };
   probe.setAttribute("aria-live", "polite");
   const probeBtn = el("button", "btn", "Probe First");
   probeBtn.type = "button";
   probeBtn.addEventListener("click", async () => {
    const draft = S.qDraft, url = draft.url.trim();
    if (S.qAddBusy || (draft.probe && !draft.probe.inspection && !draft.probe.collection)) return;
    if (!url) { toast("Enter an HTTP/HTTPS URL first.", "err"); return; }
    const controller = new AbortController();
    const state = { url, inspection: null, collection: null, controller };
    draft.probe = state;
    updateMountedProbe();
    // The read-only media probe may need up to 30s for bounded ranges and
    // 15s for local inspection. Leave room for that work, but allow a retry
    // when the network or response body stalls indefinitely.
    let timedOut = false, onAbort;
    const stopped = new Promise((_, reject) => {
     onAbort = () => reject(Object.assign(new Error("Media probe interrupted"), { name: "AbortError" }));
     controller.signal.addEventListener("abort", onAbort, { once: true });
    });
    const probePayload = { url };
    if (extractor.value) {
     probePayload.yt = true;
     const lim = limitIn.value.trim();
     if (lim) probePayload.limit = Number(lim);
    }
    const deadline = setTimeout(() => { timedOut = true; controller.abort(); }, 60000);
    try {
     const res = await Promise.race([req("/api/queue/probe_url", probePayload, controller.signal), stopped]);
     if (draft !== S.qDraft || draft.probe !== state) return;
     if (res.collection) {
      state.collection = res.collection;
      if (!extractor.value) {
       extractor.value = "best";
       S.qDraft.quality = "best";
      }
     } else if (res.inspection) {
      state.inspection = res.inspection;
     } else {
      throw new Error("No media inspection returned.");
     }
    } catch (e) {
     if (draft !== S.qDraft || draft.probe !== state) return;
     draft.probe = null;
     if (timedOut || !controller.signal.aborted) toast(timedOut ? "Media probe timed out. Try again." : (e.message || "Media inspection failed."), "err");
    } finally {
     clearTimeout(deadline);
     controller.signal.removeEventListener("abort", onAbort);
     if (draft === S.qDraft) updateMountedProbe();
    }
   });
   probeBtn.dataset.role = "q-probe";
   uIn.addEventListener("input", () => {
    S.qDraft.url = uIn.value;
    if (S.qDraft.probe?.url !== S.qDraft.url.trim()) {
     S.qDraft.probe?.controller?.abort();
     S.qDraft.probe = null;
    }
    paintProbe(probe, probeBtn);
   });
   const submitBtn = btn(S.qAddBusy ? "Queuing…" : "Enqueue URL", async () => {
     if (S.qAddBusy) return;
     const url = uIn.value.trim();
     if (!url) { toast("Enter an HTTP/HTTPS URL first.", "err"); return; }
     const payload = { url };
     if (ladder.value.trim()) payload.ladder = ladder.value.trim();
     if (target.value.trim()) payload.target_size = target.value.trim();
     if (extractor.value) {
      payload.yt = true;
      payload.quality = extractor.value === "best" ? "best" : Number(extractor.value);
      if (limitIn.value.trim()) payload.limit = Number(limitIn.value.trim());
     }
     if (pSel.value) {
      const selection = queuePresetOptions((latestQueueData || d).presets || [], pSel.value);
      if (selection.unavailable) { toast("Selected preset is unavailable. Choose another preset or Default.", "err"); return; }
      payload.preset = selection.value;
     }
     if (rIn.value.trim()) payload.rename = rIn.value.trim();
     S.qAddBusy = true;
     try {
      renderQueue(latestQueueData || d);
      const res = await req("/api/queue/enqueue", payload);
      S.qAddOpen = false;
      S.qDraft.probe?.controller?.abort();
      S.qDraft = { url: "", preset: "", rename: "" };
      if (res.collection) {
       toast(`Queued ${res.enqueued ?? 0} video(s) (${res.duplicates_skipped ?? 0} duplicate(s) skipped)`, "ok");
      } else {
       toast(`Queued ${res.name || "direct URL"}`, "ok");
      }
      await refresh();
     } finally {
      S.qAddBusy = false;
      if (S.view === "queue") renderQueue(latestQueueData || d);
      schedulePoll();
     }
    }, "btn primary");
   const cancelBtn = btn("Cancel", () => {
    if (S.qAddBusy) return;
    S.qDraft.probe?.controller?.abort();
    S.qAddOpen = false; S.qDraft = { url: "", preset: "", rename: "" }; renderQueue(latestQueueData || d); schedulePoll();
   }, "btn ghost");
   const previewList = btn("Preview exported list", () => previewExportedMediaList(url => {
    if (S.qAddBusy || S.view !== "queue" || !S.qAddOpen) return false;
    S.qDraft.probe?.controller?.abort();
    S.qDraft = {url,preset:S.qDraft.preset || "",rename:""};
    renderQueue(latestQueueData || d);
    return true;
   }), "btn sm");
   fa.append(probeBtn, submitBtn, previewList, cancelBtn);
   for (const control of [uIn, rIn, pSel, ladder, target, extractor, limitIn, submitBtn, previewList, cancelBtn]) {
    control.disabled = Boolean(S.qAddBusy);
   }
   paintProbe(probe, probeBtn);
   fc.append(f1, gr, fa, probe);
   QUEUE_ADD_FORMS.set(host, { draft: S.qDraft, key: addFormKey, node: fc });
   nodes.push(fc);
  } else {
   QUEUE_ADD_FORMS.delete(host);
  }
  let toolbar = QUEUE_TOOLBARS.get(host);
  if (!toolbar) {
   const bar = el("div", "toolbar"), search = el("input", "grow"), count = el("span", "pill num");
   search.type = "search"; search.dataset.role = "q-search"; search.placeholder = "Filter queue by filename, preset, or category…"; search.value = S.qSearch;
   search.setAttribute("aria-label", "Filter queue by filename, preset, or category");
   const stageFilter = el("select", "queue-layout");
   stageFilter.setAttribute("aria-label", "Filter queue by stage");
   for (const [value, label] of [["all", "All stages"], ["protected", "Protected jobs"], ...Object.entries(QUEUE_STAGE_LABELS).filter(([value]) => value !== "active")]) {
    stageFilter.add(new Option(label, value));
   }
   stageFilter.value = S.qStage || "all";
   const layout = el("select", "queue-layout");
   layout.setAttribute("aria-label", "Queue layout");
   for (const [value, label] of [["auto", "Auto layout"], ["cards", "Cards"], ["table", "Table"]]) {
    layout.add(new Option(label, value));
   }
   layout.value = S.qLayout || "auto";
   const pageSize = el("select", "queue-layout");
   pageSize.setAttribute("aria-label", "Queue page size");
   for (const [value, label] of [["auto", "Auto rows"], ["100", "100 per page"], ["250", "250 per page"], ["all", "All rows"]]) {
    pageSize.add(new Option(label, value));
   }
   pageSize.value = S.qPageSize || "all";
   const pageNav = el("div", "queue-pages"), pageLabel = el("span", "pill num");
   pageLabel.setAttribute("aria-live", "polite");
   toolbar = { bar, count, draw: null, hiddenScrollLeft: null, pageNav, pageLabel,
    pageIds: [], pageCount: 1, explicitPage: false };
   const pagePrev = btn("Previous page", () => {
    S.qPage = Math.max(1, (S.qPage || 1) - 1); toolbar.explicitPage = true; toolbar.draw();
   }, "btn sm", () => (S.qPage || 1) <= 1);
   const pageNext = btn("Next page", () => {
    S.qPage = Math.min(toolbar.pageCount, (S.qPage || 1) + 1); toolbar.explicitPage = true; toolbar.draw();
   }, "btn sm", () => (S.qPage || 1) >= toolbar.pageCount);
   toolbar.pagePrev = pagePrev; toolbar.pageNext = pageNext;
   pageNav.append(pagePrev, pageLabel, pageNext);
   QUEUE_TOOLBARS.set(host, toolbar);
   const resetPage = () => { S.qPage = 1; toolbar.explicitPage = true; toolbar.draw(); };
   search.addEventListener("input", () => { S.qSearch = search.value; resetPage(); });
   stageFilter.addEventListener("change", () => { S.qStage = stageFilter.value; resetPage(); });
   pageSize.addEventListener("change", () => {
    S.qPageSize = pageSize.value;
    try { localStorage.setItem("enc_queue_page_size", S.qPageSize); } catch (_) {}
    resetPage();
   });
   layout.addEventListener("change", () => {
    S.qLayout = layout.value;
    try { localStorage.setItem("enc_queue_layout", S.qLayout); } catch (_) {}
    const table = host.querySelector(".queue-table"), viewport = queueViewport(table);
    applyQueueLayout(table);
    restoreQueueViewport(host, viewport);
   });
   bar.append(search, stageFilter, layout, pageSize, pageNav, count);
  }
  const { bar, count } = toolbar;
  count.textContent = `${items.length} total`;
  const draw = () => {
   const q = S.qSearch.trim().toLowerCase(), stage = S.qStage || "all";
   const matches = items.map((it, idx) => ({ it, idx })).filter(({ it }) =>
    (stage === "all" || (stage === "protected" ? it.active : queueStage(it) === stage)) &&
    (!q || `${it._search_name || it.name} ${it.preset || ""} ${it._search_category || it.category || ""}`.toLowerCase().includes(q)));
   const mode = S.qPageSize || "all";
   const limit = mode === "auto" && items.length > 200 ? 100 :
    (mode === "100" || mode === "250" ? Number(mode) : Infinity);
   const pages = Math.max(1, Math.ceil(matches.length / limit));
   let page = S.qPage || 1;
   // Follow the current reader's visible job through background completion
   // and insertion, including when its new absolute position crosses pages.
   // Never override an explicit filter or page navigation.
   if (pages > 1 && !toolbar.explicitPage && toolbar.pageIds.length) {
    const ids = viewport?.anchor?.ids || toolbar.pageIds;
    const anchor = viewport?.anchor?.id || toolbar.pageIds[0];
    const index = Math.max(0, ids.indexOf(anchor));
    const byId = new Map(matches.map(({it}, i) => [it.id, i]));
    let found = byId.get(anchor);
    for (let i = index + 1; found == null && i < ids.length; i++) found = byId.get(ids[i]);
    for (let i = index - 1; found == null && i >= 0; i--) found = byId.get(ids[i]);
    if (found != null) page = Math.floor(found / limit) + 1;
   }
   page = Math.min(pages, Math.max(1, page));
   S.qPage = page; toolbar.explicitPage = false; toolbar.pageCount = pages;
   const first = Number.isFinite(limit) ? (page - 1) * limit : 0;
   const list = Number.isFinite(limit) ? matches.slice(first, first + limit) : matches;
   toolbar.pageIds = list.map(({it}) => it.id);
   toolbar.pageLabel.textContent = `Page ${page} of ${pages}`;
   toolbar.pageNav.hidden = pages <= 1;
   toolbar.pagePrev.disabled = page <= 1 || toolbar.pagePrev.dataset.queueBusy === "true";
   toolbar.pageNext.disabled = page >= pages || toolbar.pageNext.dataset.queueBusy === "true";
   count.textContent = pages > 1 ? `${first + 1}–${first + list.length} of ${matches.length}${q || stage !== "all" ? " matches · " + items.length + " total" : " jobs"}` :
    q || stage !== "all" ? `${matches.length} of ${items.length} jobs` : `${items.length} total`;
   const oldTable = host.querySelector(".queue-table");
   if (!list.length) {
    const message = items.length ? "No jobs match your filter." : "Queue is empty.";
    // A filter with no matches temporarily unmounts the scroll container.
    // Preserve a user's horizontal position until a result returns, but
    // do not carry it over into an entirely different, newly filled queue.
    if (!items.length) toolbar.hiddenScrollLeft = null;
    else if (oldTable) toolbar.hiddenScrollLeft = oldTable.scrollLeft;
    if (host.firstElementChild?.textContent !== message) host.replaceChildren(el("div", "empty-state", message));
    return;
   }
   // The pipeline may protect non-adjacent queue slots. Match the API's
   // minimum movable destination after the last protected slot, not the
   // first idle row; a retry-delayed item can otherwise expose invalid moves.
   const movableStart = items.reduce((start, job, index) => job.active ? index + 1 : start, 0);
   const key = JSON.stringify([presets, list, movableStart, items.length]);
   applyQueueLayout(oldTable);
   const previousState = oldTable && QUEUE_TABLE_DATA.get(oldTable);
   const updateRowState = (state) => {
    state.revision = d.revision;
    state.data = d;
   };
   if (previousState?.key === key) {
    // The revision can change without altering any visible row or action.
    // Update only the retained controls' revision, leaving native inputs open.
    for (const state of previousState.rows.values()) updateRowState(state);
    return;
   }
   const updatePosition = (state, it, idx) => {
    const label = `#${it.position ?? idx + 1}`;
    if (state.positionCell.textContent !== label) state.positionCell.textContent = label;
    if (state.moveButtons) {
     const cannotTopOrUp = idx <= movableStart;
     const cannotDown = idx + 1 < movableStart || idx >= items.length - 1;
     state.cannotTopOrUp = cannotTopOrUp;
     state.cannotDown = cannotDown;
     state.moveButtons.top.disabled = cannotTopOrUp || state.moveButtons.top.dataset.queueBusy === "true";
     state.moveButtons.up.disabled = cannotTopOrUp || state.moveButtons.up.dataset.queueBusy === "true";
     state.moveButtons.down.disabled = cannotDown || state.moveButtons.down.dataset.queueBusy === "true";
    }
   };
   const updatePresentation = (state, it) => {
    // Media probes and prefetch completion can update badges in the same row
    // while a native mobile preset selector is open. Refresh read-only cells,
    // not the row's interactive controls.
    const presentation = JSON.stringify([it.size_bytes, it.cached_bytes, it.media_seconds,
     it.category, it.codec, it.height, it.ladder, it.target_size_label, it.stage]);
    if (state.presentation === presentation) return;
    state.presentation = presentation;
    const name = el("div", "", it.name);
    const sub = el("div", "cell-sub");
    if (it.size_bytes) sub.append(el("span", "pill num", fmtBytes(it.size_bytes)));
    if (Number.isFinite(it.cached_bytes) && it.cached_bytes > 0) {
     sub.append(el("span", "pill ok num", `Cached · ${fmtBytes(it.cached_bytes)}`));
    }
    if (it.media_seconds) sub.append(el("span", "pill num", fmtDur(it.media_seconds)));
    if (it.category) sub.append(it.category === "nsfw" ? el("span", "pill crit", "🔞 NSFW") : el("span", "pill info", it.category));
    if (it.codec) sub.append(el("span", "pill mono", it.codec));
    if (it.height) sub.append(el("span", "pill num", `${it.height}p`));
    if (Array.isArray(it.ladder) && it.ladder.length) sub.append(el("span", "pill info", `Ladder ${it.ladder.map((h) => `${h}p`).join("/")}`));
    if (it.target_size_label) sub.append(el("span", "pill warn", `Target ${it.target_size_label}`));
    state.nameCell.replaceChildren(name, ...(sub.childElementCount ? [sub] : []));
    const stageLabel = QUEUE_STAGE_LABELS[queueStage(it)];
    const stageStyle = ["reserved", "delivery_pending"].includes(it.stage) ? "warn" : it.active ? "ok" : "";
    state.statusCell.replaceChildren(el("span", "pill " + stageStyle, stageLabel));
   };
   const rowStates = new Map();
   const rows = list.map(({ it, idx }) => {
    // Rebuild only when the actual controls or their identity/labels change.
    // Renumbering, read-only badges, or configuration metadata can update in place.
    const rowKey = JSON.stringify([presets, it.id, it.name, it.active, it.preset, it.id == null ? idx : null]);
    const retained = previousState?.rows.get(rowKey);
    if (retained) {
     updateRowState(retained);
     retained.item = it;
     updatePosition(retained, it, idx);
     updatePresentation(retained, it);
     rowStates.set(rowKey, retained);
     return retained.node;
    }
    const tr = el("tr");
    const rowState = { node: tr, item: it, positionCell: el("td", "num queue-position"),
     nameCell: el("td", "cell-name"), statusCell: el("td", "queue-status") };
    updateRowState(rowState);
    rowStates.set(rowKey, rowState);
    if (it.id != null) tr.dataset.queueJob = String(it.id);
    tr.setAttribute("role", "row");
    tr.append(rowState.positionCell, rowState.nameCell, rowState.statusCell);
    updatePresentation(rowState, it);
    const pre = el("td", "queue-preset");
    if (it.active) pre.append(el("span", "pill", it.preset || "Default"));
    else {
     const sel = el("select"); sel.setAttribute("aria-label", `Preset for ${it.name}`);
     const presetState = queuePresetOptions(presets, it.preset);
     for (const [value, label] of presetState.options) sel.add(new Option(label, value));
     sel.value = presetState.value;
     sel.addEventListener("change", async () => {
      if (sel.disabled) return;
      const requested = sel.value;
      sel.disabled = true;
      try {
       await mutate("/api/queue/preset", { id: it.id, preset: requested, revision: rowState.revision }, requested ? `Preset: ${requested}` : "Preset cleared");
      } catch (e) {
       toast(e.message, "err");
       // A refresh may retain this row when its saved preset is unchanged.
       // Restore the last authoritative value instead of leaving a rejected
       // optimistic selection displayed as if it had been saved.
       sel.value = queuePresetOptions(rowState.data.presets || [], rowState.item.preset).value;
       await refresh();
      } finally {
       sel.disabled = false;
      }
     });
     pre.append(sel);
    }
    tr.append(pre);
    const act = el("td", "queue-actions");
    const bx = el("div", "cell-actions");
    bx.append(btn("Inspect", () => openInspectModal(it.id), "btn xs ghost"));
    if (it.active) {
     bx.append(el("span", "pill", "Protected"));
    } else {
     bx.append(btn("Configure", () => configureJob(rowState.item,rowState.data), "btn xs primary"));
     const bTop = btn("Top", () => mutate("/api/queue/promote", { id: it.id, revision: rowState.revision }, "Promoted to top"), "btn xs", () => rowState.cannotTopOrUp);
     const bUp = btn("↑", () => mutate("/api/queue/move", { id: it.id, direction: "up", revision: rowState.revision }, "Moved up"), "btn xs", () => rowState.cannotTopOrUp);
     const bDn = btn("↓", () => mutate("/api/queue/move", { id: it.id, direction: "down", revision: rowState.revision }, "Moved down"), "btn xs", () => rowState.cannotDown);
     bTop.setAttribute("aria-label", `Move ${it.name} to top`);
     bUp.setAttribute("aria-label", `Move ${it.name} up`);
     bDn.setAttribute("aria-label", `Move ${it.name} down`);
     rowState.moveButtons = { top: bTop, up: bUp, down: bDn };
     const bRm = btn("Remove", async () => {
      const revision = rowState.revision;
      if (await confirmDialog({ title: "Remove job?", body: `Remove "${it.name}" from queue?`, confirmText: "Remove", danger: true })) {
       await mutate("/api/queue/remove", { id: it.id, revision }, "Job removed");
      }
     }, "btn xs danger");
     bx.append(bTop, bUp, bDn, bRm);
    }
    act.append(bx);
    tr.append(act);
    for (const cell of tr.children) cell.setAttribute("role", "cell");
    updatePosition(rowState, it, idx);
    return tr;
   });
   if (oldTable) {
    // Keep the native scroll element mounted, including across changed queue responses.
    const left = oldTable.scrollLeft, body = oldTable.querySelector("tbody");
    const keep = new Set(rows);
    for (const row of Array.from(body.rows)) if (!keep.has(row)) row.remove();
    rows.forEach((row, index) => {
     const current = body.rows[index];
     if (current === row) return;
     if (row.parentNode === body) row.remove();
     if (current) body.insertBefore(row, current);
     else body.append(row);
    });
    oldTable.scrollLeft = left;
    QUEUE_TABLE_DATA.set(oldTable, { key, rows: rowStates });
   } else {
    const table = makeTable(["#", "Job", "Status", "Preset", "Actions"], rows);
    table.classList.add("queue-table");
    table.tabIndex = 0;
    table.setAttribute("role", "region");
    table.setAttribute("aria-label", "Queue jobs");
    table.querySelector("table")?.setAttribute("role", "table");
    table.querySelector("tbody")?.setAttribute("role", "rowgroup");
    table.querySelector("thead")?.setAttribute("role", "rowgroup");
    table.querySelector("thead tr")?.setAttribute("role", "row");
    for (const header of table.querySelectorAll("th")) header.setAttribute("role", "columnheader");
    applyQueueLayout(table);
    QUEUE_TABLE_DATA.set(table, { key, rows: rowStates });
    host.replaceChildren(table);
    if (toolbar.hiddenScrollLeft != null) {
     if (table.dataset.queueLayout === "table") table.scrollLeft = toolbar.hiddenScrollLeft;
     toolbar.hiddenScrollLeft = null;
    }
   }
  };
  toolbar.draw = draw;
  draw();
  const upload = uploadZone(d, root.querySelector(":scope > .queue-upload-zone"));
  if (previousHost) {
   // Keep the scroller, search focus/composition, and native picker mounted.
   const keep = new Set([host, upload, bar, ...nodes]);
   for (const child of Array.from(root.children)) if (!keep.has(child)) child.remove();
   if (bar.parentNode !== root) root.insertBefore(bar, host);
   if (upload.parentNode !== root) root.insertBefore(upload, bar);
   for (const node of nodes) if (node.parentNode !== root) root.insertBefore(node, upload);
  } else {
   root.replaceChildren(...nodes, upload, bar, host);
  }
  if (wasFocused && activeRole) {
   const targetEl = root.querySelector(`[data-role="${activeRole}"]`);
   if (targetEl && targetEl !== activeEl && !targetEl.disabled) {
    targetEl.focus({ preventScroll: true });
    if (selection && targetEl.setSelectionRange) targetEl.setSelectionRange(...selection);
   }
  }
  restoreQueueViewport(host, viewport);
 }
 let latestPresetsData;
 const PRESET_EDITORS = new WeakMap();
 function renderPresets(d) {
  latestPresetsData = d;
  const root = $("view-root"), activeEl = document.activeElement, activeRole = activeEl?.dataset?.role;
  const focused = ["pre-name", "pre-description", "pre-command"].includes(activeRole);
  const selection = focused && typeof activeEl.selectionStart === "number"
   ? [activeEl.selectionStart, activeEl.selectionEnd ?? activeEl.selectionStart, activeEl.selectionDirection || "none"] : null;
  const active = d.active || {}, cat = d.catalog || [];
  const toggle = btn(S.preForm ? "Hide Editor" : S.preEdit ? "Resume Editor" : "New Preset", () => {
   if (S.preBusy) return;
   S.preForm = !S.preForm; renderPresets(latestPresetsData || d);
  }, "btn sm primary");
  toggle.disabled = Boolean(S.preBusy);
  $("view-actions").replaceChildren(toggle);
  const nodes = [];
  const ac = el("section", "card"), aTop = el("div", "card-label");
  aTop.append(el("span", "", "Active FFmpeg Configuration"), el("span", "pill ok", active.name || "Custom"));
  ac.append(aTop, el("div", "kpi-meta mono", active.summary || "(empty)"), el("pre", "cmd-block", active.command || "(none)"));
  nodes.push(ac);
  let ed = S.preEdit;
  if (S.preForm && !ed) ed = S.preEdit = { name: "", description: "", command: "", originalName: null, dirty: false };
  const cachedEditor = PRESET_EDITORS.get(root);
  if (S.preForm && cachedEditor?.draft === ed && cachedEditor.busy === Boolean(S.preBusy)) {
   // Keep the native multiline editor and mobile text composition alive
   // while unrelated preset cards or active statistics refresh.
   nodes.push(cachedEditor.node);
  } else if (S.preForm) {
   const fc = el("section", "card spacer-top");
   fc.append(el("div", "card-label", ed.originalName ? `Edit Preset · ${ed.originalName}` : "Create Preset"));
   const gr = el("div", "form-grid");
   const nIn = el("input"); nIn.type = "text"; nIn.placeholder = "hevc720_custom"; nIn.value = ed.name || "";
   const dIn = el("input"); dIn.type = "text"; dIn.placeholder = "Short description"; dIn.value = ed.description || "";
   const f1 = el("div", "field"); f1.append(el("label", "", "Preset Name ([a-z0-9_-])"), nIn);
   const f2 = el("div", "field"); f2.append(el("label", "", "Description"), dIn);
   gr.append(f1, f2);
   const cIn = el("textarea"); cIn.placeholder = 'ffmpeg -i "{}" -c:v libx265 -preset fast -crf 28 "{}" -y'; cIn.value = ed.command || "";
   for (const [input, key] of [[nIn, "name"], [dIn, "description"], [cIn, "command"]]) {
    input.dataset.role = "pre-" + key;
    input.addEventListener("input", () => { ed[key] = input.value; ed.dirty = true; });
   }
   const f3 = el("div", "field"); f3.append(el("label", "", "FFmpeg Command Template (dry-run validated)"), cIn);
   const fa = el("div", "toolbar");
   fa.append(
    btn("Validate & Save", async () => {
     if (S.preBusy) return;
     const payload = { name: nIn.value.trim(), description: dIn.value.trim(), command: cIn.value.trim() };
     S.preBusy = true;
     try {
      renderPresets(latestPresetsData || d);
      const res = await req("/api/presets/save", payload);
      S.preForm = false; S.preEdit = null;
      toast(res.validation ? `Saved · ${res.validation}` : "Preset saved", "ok");
      if (S.view === "presets") await refresh();
     } finally {
      S.preBusy = false;
      if (S.view === "presets") renderPresets(latestPresetsData || d);
     }
    }, "btn primary"),
    btn("Cancel", () => {
     if (S.preBusy) return;
     S.preForm = false; S.preEdit = null; renderPresets(latestPresetsData || d);
    }, "btn ghost")
   );
   fc.append(gr, f3, fa);
   PRESET_EDITORS.set(root, { draft: ed, busy: Boolean(S.preBusy), node: fc });
   nodes.push(fc);
  } else if (!ed) {
   PRESET_EDITORS.delete(root);
  }
  const hd = el("div", "section-head"); hd.append(el("h2", "", `Presets (${cat.length})`));
  nodes.push(hd);
  if (!cat.length) nodes.push(el("div", "empty-state", "No presets configured."));
  else {
   const grid = el("section", "card-grid");
   for (const p of cat) {
    const card = el("article", "card preset-card" + (p.active ? " is-active" : ""));
    const top = el("div", "preset-top"), tb = el("div"), bg = el("div", "cell-actions");
    tb.append(el("strong", "", p.name), el("div", "kpi-meta mono", p.summary));
    if (p.active) bg.append(el("span", "pill ok", "Active"));
    bg.append(el("span", "pill", p.custom ? "Custom" : "Built-in"));
    top.append(tb, bg); card.append(top);
    if (p.description) card.append(el("div", "kpi-meta", p.description));
    const m = p.metrics, ms = el("div", "preset-metrics num");
    for (const [l, v] of [["Jobs", m ? String(m.jobs) : "0"], ["Speed", m ? fmtNum(m.speed, "×", 2) : "—"], ["Savings", m ? fmtNum(m.savings, "%", 1) : "—"], ["SSIM / GB", m ? `${fmtNum(m.ssim, "", 3)} · ${fmtNum(m.saved_gb, "G", 2)}` : "—"]]) {
     const c = el("div"); c.append(el("span", "", l), el("strong", "", v)); ms.append(c);
    }
    card.append(ms);
    const ft = el("div", "preset-foot");
    const bAct = btn(p.active ? "Active" : "Activate", () => mutate("/api/presets/activate", { name: p.name }, `Activated ${p.name}`), p.active ? "btn sm" : "btn sm primary");
    bAct.disabled = p.active;
    ft.append(
     bAct,
     btn("Edit", async () => {
      if (S.preBusy) return;
      if (S.preEdit?.originalName === p.name) {
       S.preForm = true; renderPresets(latestPresetsData || d); window.scrollTo({ top: 0, behavior: "smooth" }); return;
      }
      if (S.preEdit?.dirty && !(await confirmDialog({ title: "Discard unsaved preset edits?", body: "Open another preset instead?", confirmText: "Discard edits", danger: true }))) return;
      if (S.preBusy || S.view !== "presets") return;
      S.preEdit = { name: p.name, description: p.description || "", command: p.command, originalName: p.name, dirty: false };
      S.preForm = true; renderPresets(latestPresetsData || d); window.scrollTo({ top: 0, behavior: "smooth" });
     }, "btn sm ghost"),
     btn("Delete", async () => {
      if (await confirmDialog({ title: `Delete preset "${p.name}"?`, body: "Removes this preset from storage.", confirmText: "Delete", danger: true })) {
       await mutate("/api/presets/delete", { name: p.name, confirm: true }, `Deleted ${p.name}`);
      }
     }, "btn sm danger")
    );
    card.append(ft);
    grid.append(card);
   }
   nodes.push(grid);
  }
  const keep = new Set(nodes);
  for (const child of Array.from(root.children)) if (!keep.has(child)) child.remove();
  nodes.forEach((node, index) => {
   const current = root.children[index];
   if (current === node) return;
   if (current) root.insertBefore(node, current);
   else root.append(node);
  });
  if (S.preBusy) {
   for (const control of root.querySelectorAll("button, input, textarea, select")) control.disabled = true;
  } else if (focused) {
   const input = root.querySelector(`[data-role="${activeRole}"]`);
   if (input && input !== activeEl) {
    input.focus({ preventScroll: true });
    if (selection && input.setSelectionRange) input.setSelectionRange(...selection);
   }
  }
 }
 const AUTORULE_EDITORS = new WeakMap();
 function syncAutoruleEditor(editor) {
  const state = editor && AUTORULE_EDITORS.get(editor);
  if (!state) return;
  state.input.disabled = state.add.disabled = Boolean(S.autoruleBusy);
  state.add.textContent = S.autoruleBusy ? "Adding…" : "Add Rule";
  for (const chip of state.chips) chip.disabled = Boolean(S.autoruleBusy);
 }
 function renderAutorules(d) {
  const root = $("view-root");
  const tableScrollLeft = root.querySelector(":scope > .table-wrap")?.scrollLeft || 0;
  $("view-actions").replaceChildren(el("span", "pill num", `${d.total || 0} rules`));
  let editor = root.querySelector(":scope > .autorule-editor");
  if (!editor) {
   editor = el("div", "autorule-editor");
   const ac = el("section", "card");
   ac.append(el("div", "card-label", "Add Routing Rule"));
   const bar = el("div", "toolbar spacer-top"), sp = el("input", "grow mono");
   sp.type = "text"; sp.placeholder = "category=anime -> preset=hevc720_railway";
   sp.setAttribute("aria-label", "Autorule specification");
   sp.value = S.autoruleDraft || "";
   sp.addEventListener("input", () => { S.autoruleDraft = sp.value; });
   const mountedEditor = () => S.view === "autorules" ? root.querySelector(":scope > .autorule-editor") : null;
   const addB = btn("Add Rule", async () => {
    if (S.autoruleBusy) return;
    const spec = sp.value.trim();
    if (!spec) { toast("Enter a rule spec first.", "err"); return; }
    S.autoruleDraft = sp.value;
    S.autoruleBusy = true;
    syncAutoruleEditor(mountedEditor());
    try {
     await req("/api/autorules/add", { spec });
     S.autoruleDraft = "";
     const mounted = AUTORULE_EDITORS.get(mountedEditor());
     if (mounted) mounted.input.value = "";
     toast("Autorule added", "ok");
     if (S.view === "autorules") await refresh();
    } finally {
     S.autoruleBusy = false;
     syncAutoruleEditor(mountedEditor());
    }
   }, "btn primary");
   sp.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.isComposing && !S.autoruleBusy) addB.click(); });
   bar.append(sp, addB); ac.append(bar);
   const ref = el("details", "syntax-ref");
   ref.open = Boolean(S.autoruleSyntaxOpen);
   ref.addEventListener("toggle", () => { S.autoruleSyntaxOpen = ref.open; });
   ref.append(el("summary", "", "Autorule Syntax Reference & Examples"));
   const sb = el("div", "syntax-body");
   sb.append(
    el("div", "", "Format: <matchers> -> <actions>. Post-probe matchers run after ffprobe."),
    el("div", "mono", "Matchers: *, category:anime, chat:<id>, re:<regex>, size>2G, height>=1080, dur>45m, vcodec:hevc, hdr:true, fps>50, kbps>4500, alang:jpn, slang:ara"),
    el("div", "mono", "Actions: preset=<name>, target=500M|tg2g, pri=high|normal|low, autocrop=on|off, tonemap=auto|hable|mobius|off, norm=on|off, spoiler=on|off, skip=compact|copy")
   );
   const chips = el("div", "chip-row"), chipButtons = [];
   for (const ex of ["category=anime -> preset=hevc720_railway", "height>=1080 size>2G -> preset=hevc720_10bit pri=low", "hdr:true -> tonemap=hable preset=hevc720_10bit", "re:1080p -> preset=fast720 autocrop=on"]) {
    const c = el("button", "chip", ex); c.type = "button";
    c.addEventListener("click", () => { if (S.autoruleBusy) return; S.autoruleDraft = sp.value = ex; sp.focus(); });
    chipButtons.push(c); chips.append(c);
   }
   sb.append(chips); ref.append(sb);
   editor.append(ac, ref);
   AUTORULE_EDITORS.set(editor, {input: sp, add: addB, chips: chipButtons});
  }
  syncAutoruleEditor(editor);
  const items = d.items || [];
  const list = items.length ? makeTable(["#", "Rule Specification", "Stage", "Actions"], items.map((r) => {
   const tr = el("tr"), st = el("td"), act = el("td");
   st.append(el("span", "pill " + (r.needs_probe ? "info" : "ok"), r.needs_probe ? "Post-probe" : "Pre-probe"));
   act.append(btn("Delete", async () => {
    if (await confirmDialog({ title: `Delete autorule #${r.index}?`, body: r.summary, confirmText: "Delete", danger: true })) {
     await mutate("/api/autorules/delete", { index: r.index, revision: d.revision, confirm: true }, "Autorule deleted");
    }
   }, "btn xs danger"));
   tr.append(el("td", "num", `#${r.index}`), el("td", "cell-name mono", r.summary), st, act);
   return tr;
  })) : el("div", "empty-state", "No autorules defined yet.");
  if (editor.parentNode === root) {
   // Keep the text field, caret, mobile keyboard, and expanded reference alive
   // across background polls; replace only the displayed ordered rules.
   for (const child of Array.from(root.children)) if (child !== editor) child.remove();
   root.append(list);
  } else root.replaceChildren(editor, list);
  if (items.length) list.scrollLeft = tableScrollLeft;
 }
 let latestRssSnapshot;
 const RSS_FORMS = new WeakMap();
 function syncRssForm(form, presets) {
  const controls = form && RSS_FORMS.get(form);
  if (!controls) return;
  const { fields, submit, cancel } = controls;
  const preset = fields.preset;
  const choice = queuePresetOptions(presets, preset.value, "Default preset (/l)");
  const optionsKey = JSON.stringify(choice.options);
  if (optionsKey !== controls.optionsKey) {
   preset.replaceChildren(...choice.options.map(([value, label]) => new Option(label, value)));
   preset.value = choice.value;
   S.rssDraft.preset = choice.value;
   controls.optionsKey = optionsKey;
  }
  for (const field of Object.values(fields)) field.disabled = Boolean(S.rssAddBusy);
  submit.disabled = cancel.disabled = Boolean(S.rssAddBusy);
  submit.textContent = S.rssAddBusy ? "Adding…" : "Add RSS Feed";
 }
 function renderRss(d) {
  latestRssSnapshot = d;
  const root = $("view-root");
  const tableScrollLeft = root.querySelector(":scope > .table-wrap")?.scrollLeft || 0;
  let form = S.rssAddOpen ? root.querySelector(":scope > .rss-add-form") : null;
  S.rssDraft ||= {};
  const items = d.items || [], presets = d.presets || [];
  S.rssRunning = Boolean(d.running);
  const addB = btn(S.rssAddOpen ? "Hide Form" : "Add Feed", () => { S.rssAddOpen = !S.rssAddOpen; renderRss(latestRssSnapshot); }, "btn sm primary");
  const chkB = btn(d.running ? "Checking…" : "Check Feeds Now", async () => {
   const res = await req("/api/rss/check", {});
   toast(res.message || (res.started ? "RSS poll started in background" : "RSS check skipped"), res.started ? "ok" : "info");
   await refresh();
  }, "btn sm");
  chkB.disabled = Boolean(d.running || !d.rss_chat_configured);
  $("view-actions").replaceChildren(addB, chkB, btn("Refresh", refresh, "btn sm ghost"));
  const nodes = [];
  if (!d.rss_chat_configured || d.running) {
   const strip = el("div", "health-strip");
   if (!d.rss_chat_configured) strip.append(el("span", "pill warn", "RSS_CHAT not configured — automatic/manual polls require RSS_CHAT"));
   if (d.running) strip.append(el("span", "pill info", "RSS poll currently running…"));
   nodes.push(strip);
  }
  const formPosition = nodes.length;
  if (S.rssAddOpen && !form) {
   const fc = el("section", "card spacer-bot rss-add-form");
   fc.append(el("div", "card-label", "Subscribe New RSS Feed"));
   const g1 = el("div", "form-grid");
   const tIn = el("input"); tIn.type = "text"; tIn.placeholder = "e.g. SubPlease_1080p";
   const uIn = el("input"); uIn.type = "url"; uIn.placeholder = "https://feeds.example.com/rss.xml";
   const fT = el("div", "field"); fT.append(el("label", "", "Feed Title (unique key)"), tIn);
   const fU = el("div", "field"); fU.append(el("label", "", "RSS Feed URL (http/https)"), uIn);
   g1.append(fT, fU);
   const g2 = el("div", "form-grid");
   const pSel = el("select"); pSel.setAttribute("aria-label", "RSS feed preset");
   const initialChoice = queuePresetOptions(presets, S.rssDraft.preset, "Default preset (/l)");
   for (const [value, label] of initialChoice.options) pSel.add(new Option(label, value));
   pSel.value = initialChoice.value;
   const iIn = el("input"); iIn.type = "text"; iIn.placeholder = "Optional: 1080p|HEVC or x265";
   const eIn = el("input"); eIn.type = "text"; eIn.placeholder = "Optional: CAM|TS";
   const fP = el("div", "field"); fP.append(el("label", "", "Preset (optional)"), pSel);
   const fI = el("div", "field"); fI.append(el("label", "", "Include Filter (a or b|c)"), iIn);
   const fE = el("div", "field"); fE.append(el("label", "", "Exclude Filter (a or b|c)"), eIn);
   g2.append(fP, fI, fE);
   const fields = { title: tIn, url: uIn, preset: pSel, inf: iIn, exf: eIn };
   for (const [key, field] of Object.entries(fields)) {
    if (key !== "preset") field.value = S.rssDraft[key] || "";
    field.addEventListener(key === "preset" ? "change" : "input", () => { S.rssDraft[key] = field.value; });
   }
   const fa = el("div", "toolbar");
   const syncMountedForm = () => {
    if (S.view === "rss" && S.rssAddOpen) {
     syncRssForm(root.querySelector(":scope > .rss-add-form"), latestRssSnapshot?.presets || []);
    }
   };
   const submit = btn("Add RSS Feed", async () => {
    if (S.rssAddBusy) return;
    const title = tIn.value.trim(), url = uIn.value.trim();
    if (!title || !url) { toast("Title and RSS URL are required.", "err"); return; }
    const choice = queuePresetOptions(latestRssSnapshot?.presets || [], pSel.value);
    if (choice.unavailable) { toast("Choose an available preset or the default.", "err"); return; }
    for (const [key, field] of Object.entries(fields)) S.rssDraft[key] = field.value;
    const payload = { title, url };
    if (choice.value) payload.preset = choice.value;
    if (iIn.value.trim()) payload.inf = iIn.value.trim();
    if (eIn.value.trim()) payload.exf = eIn.value.trim();
    S.rssAddBusy = true;
    syncMountedForm();
    try {
     await req("/api/rss/add", payload);
     S.rssDraft = {};
     S.rssAddOpen = false;
     toast(`Subscribed "${title}"`, "ok");
     if (S.view === "rss") await refresh();
    } finally {
     S.rssAddBusy = false;
     syncMountedForm();
    }
   }, "btn primary");
   const cancel = btn("Cancel", () => {
    if (S.rssAddBusy) return;
    S.rssDraft = {};
    S.rssAddOpen = false;
    renderRss(latestRssSnapshot);
   }, "btn ghost");
   fa.append(submit, cancel);
   fc.append(g1, g2, fa);
   RSS_FORMS.set(fc, { fields, submit, cancel, optionsKey: JSON.stringify(initialChoice.options) });
   form = fc;
  }
  if (form) syncRssForm(form, presets);
  if (!items.length) {
   nodes.push(el("div", "empty-state", "No RSS feeds configured yet. Click \"Add Feed\" to subscribe."));
  } else {
   nodes.push(makeTable(["Feed", "Status", "Routing & Filters", "Last Entry", "Actions"], items.map((it) => {
    const tr = el("tr"), fd = el("td", "cell-name"), st = el("td"), rt = el("td"), le = el("td", "cell-name"), act = el("td"), bx = el("div", "cell-actions");
    fd.append(el("div", "", it.title), el("div", "kpi-meta mono", it.link));
    st.append(el("span", "pill " + (it.paused ? "warn" : "ok"), it.paused ? "Paused" : "Active"));
    rt.append(el("div", "mono", it.command || "/l"));
    const fl = el("div", "cell-sub");
    if (it.preset) fl.append(el("span", "pill info", it.preset));
    if (it.inf) fl.append(el("span", "pill ok", `+ ${it.inf}`));
    if (it.exf) fl.append(el("span", "pill warn", `- ${it.exf}`));
    if (fl.childElementCount) rt.append(fl);
    le.append(el("div", "", it.last_title || "—"));
    if (it.last_feed) le.append(el("div", "kpi-meta mono", it.last_feed));
    bx.append(
     btn(it.paused ? "Resume" : "Pause", async () => { const res = await mutate("/api/rss/toggle", { title: it.title, paused: !it.paused }); toast(res.paused ? `Paused ${it.title}` : `Resumed ${it.title}`, "ok"); }, it.paused ? "btn xs primary" : "btn xs"),
     btn("Delete", async () => {
      if (await confirmDialog({ title: `Delete RSS feed "${it.title}"?`, body: it.link, confirmText: "Delete", danger: true })) {
       await mutate("/api/rss/delete", { title: it.title, confirm: true }, `Deleted ${it.title}`);
      }
     }, "btn xs danger")
    );
    act.append(bx);
    tr.append(fd, st, rt, le, act);
    return tr;
   })));
  }
  if (form?.parentNode === root) {
   // A running check updates the feed list, not the in-progress subscription form.
   for (const child of Array.from(root.children)) if (child !== form) child.remove();
   root.prepend(...nodes.slice(0, formPosition));
   root.append(...nodes.slice(formPosition));
  } else {
   if (form) nodes.splice(formPosition, 0, form);
   root.replaceChildren(...nodes);
  }
  const table = root.querySelector(":scope > .table-wrap");
  if (table) table.scrollLeft = tableScrollLeft;
 }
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
  const expBtn = btn("Export CSV", () => exportHistoryCsv(totalCount, frozenQs), "btn sm history-export");
  expBtn.disabled = !totalCount;
  const viewActions = $("view-actions");
  let refreshHistory = viewActions.querySelector(".history-refresh");
  if (!refreshHistory) refreshHistory = btn("Refresh History", () => refresh(), "btn sm history-refresh");
  if (refreshHistory.parentNode === viewActions) {
   // Preserve the manual refresh control and its focus while replacing the
   // export button's frozen count/query with the new committed snapshot.
   for (const child of Array.from(viewActions.children)) if (child !== refreshHistory) child.remove();
   viewActions.insertBefore(expBtn, refreshHistory);
  } else {
   viewActions.replaceChildren(expBtn, refreshHistory);
  }
  const kpi = el("section", "kpi-grid");
  const count = sum.total_jobs ?? totalCount;
  const measured = Number.isInteger(sum.measured_size_jobs) ? sum.measured_size_jobs : null;
  const net = measured != null ? sum.measured_saved_bytes : sum.total_saved_bytes;
  const netInput = measured != null ? sum.measured_input_bytes : sum.total_input_bytes;
  const pct = Number.isFinite(net) && Number.isFinite(netInput) && netInput > 0
   ? Math.abs(net / netInput * 100) : null;
  const netDetail = [];
  if (Number.isFinite(pct)) netDetail.push(net === 0 ? "No net size change" : `${pct.toFixed(1)}% ${net < 0 ? "growth" : "reduction"}`);
  if (measured != null) netDetail.push(`${measured}/${count} jobs with both sizes`);
  kpi.append(
   kpiCard("Filtered Jobs", String(sum.total_jobs ?? d.total ?? 0), `Remux: ${sum.remux_count || 0} · SW Fallback: ${sum.fallback_count || 0}`),
   kpiCard(measured != null && measured < count ? "Recorded Volume" : "Volume Processed", fmtBytes(sum.total_input_bytes), `Output: ${fmtBytes(sum.total_output_bytes)}`),
   kpiCard(net < 0 ? "Net Growth" : "Net Saved", fmtBytes(Number.isFinite(net) ? Math.abs(net) : null), netDetail.join(" · ") || "—"),
   kpiCard("Avg SSIM", sum.avg_ssim != null ? Number(sum.avg_ssim).toFixed(4) : "—", "Measured encodes")
  );
  const nodes = [kpi];
  if (Number(life.total_jobs || 0) > Number(life.retained_records || 0)) {
   const parts = [
    `Retained window: ${life.retained_records} of ${life.total_jobs} lifetime jobs (max ${life.max_records ?? 2000})`,
   ];
   if (life.total_input_bytes != null) parts.push(`Lifetime processed: ${fmtBytes(life.total_input_bytes)}`);
   if (life.total_saved_bytes != null) parts.push(`Lifetime saved: ${fmtBytes(life.total_saved_bytes)}`);
   nodes.push(el("div", "kpi-meta num spacer-bot", parts.join(" · ")));
  }
  const chartCard = el("section", "card");
  chartCard.append(el("div", "card-label", "14-Day Daily Savings (GB)"), svgDailyChart(d.daily));
  const toolbarKey = JSON.stringify([frozenQs, fac.presets || [], fac.codecs || [], fac.categories || []]);
  let bar = root.querySelector(".history-toolbar"), qIn = bar?.querySelector(".history-search");
  if (!bar || bar.dataset.historyToolbar !== toolbarKey || !qIn) {
   bar = el("div", "toolbar spacer-top history-toolbar");
   bar.dataset.historyToolbar = toolbarKey;
   qIn = el("input", "grow history-search");
   qIn.type = "search"; qIn.placeholder = "Search filename, preset, codec…";
   qIn.setAttribute("aria-label", "Search encode history");
   qIn.value = S.hist.searchDraft ?? S.hist.q;
   qIn.addEventListener("input", () => { S.hist.searchDraft = qIn.value; });
   // Keep the unsubmitted text separate from the query used for results/export.
   const runSearch = () => {
    S.hist.searchDraft = qIn.value;
    S.hist.q = qIn.value; S.hist.page = 1; return refresh();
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
   bar.append(
    qIn,
    mkSel("All presets", fac.presets, S.hist.preset, (v) => (S.hist.preset = v)),
    mkSel("All codecs", fac.codecs, S.hist.codec, (v) => (S.hist.codec = v)),
    mkSel("All categories", fac.categories, S.hist.category, (v) => (S.hist.category = v)),
    sortS,
    btn("Search", runSearch, "btn sm primary")
   );
  }
  // Keep one semantic table on desktop and label every metric for its narrow card layout.
  const historyCell = (label, ...content) => {
   const td = el("td", "history-metric");
   const heading = el("span", "history-cell-label", label);
   heading.setAttribute("aria-hidden", "true");
   td.append(heading, ...content);
   return td;
  };
  const rowSignature = JSON.stringify(items);
  const reuseTable = items.length > 0 && oldTable?.dataset.historyViewport === viewportKey
   && HISTORY_TABLE_SIGNATURES.get(oldTable) === rowSignature;
  const tbl = reuseTable ? oldTable : items.length ? makeTable(["Job", "Preset / Codec", "Size", "Saved", "SSIM", "Encode Time", "Completed"], items.map((r, idx) => {
   const tr = el("tr"), nm = el("td", "cell-name history-job" + (r.history_id ? " has-media" : "")), tags = el("div", "cell-sub history-actions");
   if (thumbKeys[idx]) tr.dataset.historyRow = thumbKeys[idx];
   nm.append(el("div", "history-name", r.name || "—"));
   if (r.history_id) {
    tags.append(btn("Watch", () => watch(r), "btn xs primary"), downloadLink(r.history_id));
    nm.prepend(historyThumb(r, tags, thumbKeys[idx]));
   }
   if (r.category) tags.append(r.category === "nsfw" ? el("span", "pill crit", "🔞 NSFW") : el("span", "pill info", r.category));
   if (r.remuxed) tags.append(el("span", "pill ok", "Remux"));
   if (r.fallback) tags.append(el("span", "pill warn", "SW Fallback"));
   if (r.quality_retry) tags.append(el("span", "pill info", "Quality Retry"));
   if (r.quality_below_threshold) tags.append(el("span", "pill crit", "Low SSIM"));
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
  if (items.length && !reuseTable) {
   tbl.classList.add("history-table");
   tbl.dataset.historyViewport = viewportKey;
   HISTORY_TABLE_SIGNATURES.set(tbl, rowSignature);
  }
  const pages = Math.max(1, Math.ceil((d.total || 0) / 50));
  const pager = el("div", "pager"), pb = el("div", "cell-actions");
  const prev = btn("Previous", () => { S.hist.page = Math.max(1, S.hist.page - 1); return refresh(); }, "btn sm");
  const next = btn("Next", () => { S.hist.page += 1; return refresh(); }, "btn sm");
  prev.disabled = d.page <= 1; next.disabled = d.page >= pages;
  pb.append(prev, next);
  pager.append(el("span", "kpi-meta num", `Page ${d.page} of ${pages} (${d.total || 0} total)`), pb);
  nodes.push(chartCard, bar, tbl, pager);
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
 function renderQuarantine(d) {
  const root = $("view-root");
  const tableScrollLeft = root.querySelector(":scope > .table-wrap")?.scrollLeft || 0;
  const items = d.items || [];
  const rAll = btn(`Replay All (${items.length})`, async () => {
   if (!(await confirmDialog({ title: "Replay all quarantined jobs?", body: `Requeue all ${items.length} held job(s)?`, confirmText: "Replay All" }))) return;
   const res = await mutate("/api/quarantine/replay_all", { revision: d.revision, confirm: true });
   toast(res.message || "Replayed quarantined jobs", "ok");
  }, "btn sm primary");
  const cAll = btn("Clear All", async () => {
   if (!(await confirmDialog({ title: "Clear all quarantined jobs?", body: `Permanently drop all ${items.length} held job(s)?`, confirmText: "Clear All", danger: true }))) return;
   const res = await mutate("/api/quarantine/clear_all", { revision: d.revision, confirm: true });
   toast(res.message || "Cleared quarantine", "ok");
  }, "btn sm danger");
  rAll.disabled = !items.length; cAll.disabled = !items.length;
  $("view-actions").replaceChildren(rAll, cAll);
  if (!items.length) { root.replaceChildren(el("div", "empty-state", "Quarantine is empty — no permanently held jobs.")); return; }
  root.replaceChildren(makeTable(["Job", "Error Group", "Count", "Last Error", "Actions"], items.map((it) => {
   const tr = el("tr"), nm = el("td", "cell-name"), gp = el("td"), act = el("td"), bx = el("div", "cell-actions");
   nm.append(el("div", "", it.name));
   if (it.timestamp) nm.append(el("div", "kpi-meta num", fmtTime(it.timestamp)));
   const grp = it.error_group || it.reason || "Other";
   gp.append(el("span", "pill " + (["OOM", "Corrupt", "Storage"].includes(grp) ? "crit" : "warn"), grp));
   bx.append(
    btn("Replay", async () => { const res = await mutate("/api/quarantine/replay", { id: it.id, revision: d.revision }); toast(res.message || "Requeued", "ok"); }, "btn xs primary"),
    btn("Clear", async () => {
     if (await confirmDialog({ title: "Clear quarantined job?", body: `Drop "${it.name}" from quarantine?`, confirmText: "Clear", danger: true })) {
      const res = await mutate("/api/quarantine/clear", { id: it.id, revision: d.revision, confirm: true });
      toast(res.message || "Cleared", "ok");
     }
    }, "btn xs danger")
   );
   act.append(bx);
   tr.append(nm, gp, el("td", "num", `×${it.count}`), el("td", "cell-name mono", it.error_message || "—"), act);
   return tr;
  })));
  const table = root.querySelector(":scope > .table-wrap");
  if (table) table.scrollLeft = tableScrollLeft;
 }
 async function downloadBackup() {
  const res = await fetch("/api/backup/download");
  if (res.status === 401) { location.replace("/login"); return; }
  if (!res.ok) throw new Error(`Backup download failed (${res.status})`);
  const m = (res.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/);
  const fname = m ? m[1] : "enc-v2-backup.json.gz";
  const url = URL.createObjectURL(await res.blob()), a = document.createElement("a");
  a.href = url; a.download = fname; document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  const warnCount = Number(res.headers.get("X-Backup-Warnings") || 0);
  toast(
   warnCount > 0
    ? `Downloaded ${fname} (${warnCount} warning${warnCount === 1 ? "" : "s"})`
    : `Downloaded ${fname}`,
   warnCount > 0 ? "warn" : "ok"
  );
  await refresh();
 }
 const OPS_LOG_SIGNATURES = new WeakMap();
 const OPS_LOG_INSIGHTS = new WeakMap();
 const opsSeverity = level => {
  const name = String(level || "INFO").toUpperCase();
  return name === "WARN" || name === "WARNING" ? "WARN"
   : name === "ERROR" || name === "CRITICAL" ? "ERROR" : name;
 };
 const opsLogSummary = rows => {
  const counts = { ALL: rows.length, ISSUES: 0, WARN: 0, ERROR: 0, INFO: 0 };
  const sources = new Map();
  let lastIssue = null;
  for (const rec of rows) {
   const level = opsSeverity(rec.level);
   if (["WARN", "ERROR", "INFO"].includes(level)) counts[level]++;
   if (level !== "WARN" && level !== "ERROR") continue;
   counts.ISSUES++;
   lastIssue = rec.ts;
   const logger = dashboardPrivacyText(String(rec.logger || "bot"), false, DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges);
   sources.set(logger, (sources.get(logger) || 0) + 1);
  }
  return { counts, lastIssue, sources: [...sources].sort((a,b) => b[1]-a[1] || a[0].localeCompare(b[0])).slice(0,3) };
 };
 function renderOps(d) {
  const root = $("view-root");
  if (Array.isArray(d.logs)) S.liveLogs = d.logs.slice(-250);
  $("view-actions").replaceChildren(
   btn("Sessions", sessions, "btn sm"),
   btn("Download .json.gz Backup", downloadBackup, "btn sm primary"),
   btn("Run Safe Cleanup", async () => {
    if (!(await confirmDialog({ title: "Run safe workspace cleanup?", body: "Removes stale orphan files (>1h) from inactive workspace/temp directories. Active jobs and SQLite files are protected.", confirmText: "Run cleanup" }))) return;
    const res = await mutate("/api/ops/cleanup", {});
    toast(`Removed ${res.files_removed || 0} file(s), reclaimed ${fmtNum(res.reclaimed_mb, " MB", 2)}`, "ok");
   }, "btn sm")
  );
  const kpi = el("section", "kpi-grid");
  const uptimeCard = kpiCard("Bot Uptime", fmtDur(d.uptime_seconds), `DB: ${d.db_mode || "Local"} · Stream: ${S.sseLive ? "SSE Live" : "Polling"}`);
  const uptimeValue = uptimeCard.querySelector(".kpi-val");
  if (uptimeValue) uptimeValue.id = "ops-uptime";
  kpi.append(
   uptimeCard,
   kpiCard("Error Ring", String(d.error_count || 0), `Quarantine held: ${d.quarantine_count || 0}`),
   kpiCard("Active Preset", d.active_preset?.name || "Custom", d.active_preset?.summary || "—"),
   kpiCard("Last Backup", d.last_backup_at ? fmtTime(d.last_backup_at) : "None yet", d.last_cleanup_at ? `Cleanup: ${fmtTime(d.last_cleanup_at)}` : "No cleanup run")
  );
  const hd = el("div", "section-head");
  const acts = el("div", "cell-actions");
  acts.append(
   btn("Clear Live Logs", async () => {
    if (await confirmDialog({ title: "Clear live log ring?", body: "Clear all in-memory INFO/WARN/ERROR log entries?", confirmText: "Clear logs", danger: true })) {
     await mutate("/api/ops/clear_logs", {}, "Live log ring cleared");
     S.liveLogs = [];
    }
   }, "btn sm ghost"),
   btn("Clear Error Ring", async () => {
    if (await confirmDialog({ title: "Clear error ring?", body: "Clear all warning/error entries from the error ring?", confirmText: "Clear errors", danger: true })) {
     await mutate("/api/ops/clear_errors", {}, "Error ring cleared");
    }
   }, "btn sm danger")
  );
  const logTitle = el("h2", "", `Live Bot Log Tail (${S.liveLogs.length})`);
  hd.append(logTitle, acts);

  let bar = root.querySelector(".ops-log-filters");
  if (!bar) {
   // Keep native input, caret, focus and mobile keyboard during full polling.
   bar = el("div", "toolbar ops-log-filters");
   const sr = el("input", "grow");
   sr.type = "search"; sr.placeholder = "Filter logs by logger or message…"; sr.value = S.opsSearch;
   sr.setAttribute("aria-label", "Filter logs by logger or message");
   const lvlSel = el("select", "ops-level-select"); lvlSel.setAttribute("aria-label", "Log level filter");
   for (const lv of ["ALL", "ISSUES", "INFO", "WARN", "ERROR"]) {
    const o = new Option(`Level: ${lv}`, lv); o.selected = S.opsLevel === lv; lvlSel.add(o);
   }
   const autoLbl = el("label", "toggle-lbl"), autoCb = el("input");
   autoCb.type = "checkbox"; autoCb.checked = S.opsAutoScroll;
   autoCb.addEventListener("change", () => {
    S.opsAutoScroll = autoCb.checked;
    if (S.opsAutoScroll) S.opsLogDraw?.();
   });
   sr.addEventListener("input", () => { S.opsSearch = sr.value; S.opsLogDraw?.(false); });
   lvlSel.addEventListener("change", () => { S.opsLevel = lvlSel.value; S.opsLogDraw?.(false); });
   autoLbl.append(autoCb, el("span", "", "Auto-scroll"));
   bar.append(sr, lvlSel, autoLbl);
  }

  const insights = root.querySelector(".ops-log-insights") || el("section", "card ops-log-insights");
  let insightState = OPS_LOG_INSIGHTS.get(insights);
  if (!insightState) {
   const head = el("div", "card-label");
   head.append(el("span", "", "Log health"), el("span", "pill", "Retained tail · up to 250"));
   const buttons = el("div", "ops-log-counts");
   buttons.setAttribute("role", "group");
   buttons.setAttribute("aria-label", "Quick log filters");
   const fields = new Map();
   for (const [level, label, tone] of [["ALL","All",""], ["ISSUES","Issues","warn"], ["WARN","Warnings","warn"], ["ERROR","Errors","crit"], ["INFO","Info","info"]]) {
    const b = el("button", "ops-log-filter" + (tone ? " " + tone : ""));
    b.type = "button";
    b.dataset.level = level;
    const count = el("strong", "num", "0");
    b.append(el("span", "", label), count);
    b.addEventListener("click", () => {
     S.opsLevel = level;
     const select = bar.querySelector(".ops-level-select");
     if (select) select.value = level;
     S.opsLogDraw?.(false);
    });
    buttons.append(b);
    fields.set(level, { b, count });
   }
   const last = el("p", "kpi-meta"), sources = el("div", "ops-log-sources");
   insightState = { fields, last, sources, signature: null };
   OPS_LOG_INSIGHTS.set(insights, insightState);
   insights.append(head, buttons, last, sources);
  }
  const host = root.querySelector(".ops-log-host") || el("div", "ops-log-host");
  const draw = (keepPosition = true) => {
   const q = S.opsSearch.trim().toLowerCase(), lv = S.opsLevel;
   const src = S.liveLogs;
   logTitle.textContent = `Live Bot Log Tail (${src.length})`;
   const digest = opsLogSummary(src);
   for (const [level, field] of insightState.fields) {
    const number = String(digest.counts[level]);
    if (field.count.textContent !== number) field.count.textContent = number;
    const selected = level === lv;
    if (field.selected !== selected) { field.selected = selected; field.b.setAttribute("aria-pressed", String(selected)); }
   }
   const lastText = digest.counts.ISSUES
    ? `Latest issue: ${digest.lastIssue != null ? fmtTime(digest.lastIssue) : "time unavailable"}`
    : "No warnings or errors in the retained log tail.";
   if (insightState.last.textContent !== lastText) insightState.last.textContent = lastText;
   const digestSignature = JSON.stringify(digest.sources);
   if (insightState.signature !== digestSignature) {
    insightState.signature = digestSignature;
    insightState.sources.replaceChildren(...digest.sources.map(([logger, count]) =>
     el("span", "pill warn", `${logger} · ${count} issue${count === 1 ? "" : "s"}`)));
   }
   const rows = src.filter((r) => {
    const rl = String(r.level || "INFO").toUpperCase(), severity = opsSeverity(rl);
    if (lv === "ISSUES" && severity !== "WARN" && severity !== "ERROR") return false;
    if (lv !== "ALL" && lv !== "ISSUES" && severity !== lv) return false;
    return !q || `${rl} ${r.logger} ${r.message}`.toLowerCase().includes(q);
   });
   if (!rows.length) { host.replaceChildren(el("div", "empty-state", src.length ? "No log entries match your filter." : "No log events captured yet.")); return; }
   // Anchor the paused viewport to the log sequence, not its list index:
   // the bounded ring can discard older rows as new entries arrive.
   const previous = host.querySelector(".log-list");
   // A REST poll can return cloned but identical rows. Compare only the
   // displayed projection, not private raw message text, and avoid rebuilding
   // the bounded ring (including any current native selection/scroll state).
   const projected = rows.map(rec => [
    rec.seq != null ? String(rec.seq) : null,
    String(rec.level || "INFO").toUpperCase(),
    dashboardPrivacyText(rec.logger || "bot", false, DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges),
    fmtTime(rec.ts),
    dashboardPrivacyText(rec.message || "", DASHBOARD_PRIVACY.dashboard_hide_filenames, DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges),
   ]);
   const signature = JSON.stringify(projected);
   if (keepPosition && previous && OPS_LOG_SIGNATURES.get(previous) === signature) {
    if (S.opsAutoScroll) previous.scrollTop = previous.scrollHeight;
    return;
   }
   let anchor = null;
   if (keepPosition && !S.opsAutoScroll && previous) {
    const viewportTop = previous.getBoundingClientRect().top;
    const visible = Array.from(previous.children).find(row => row.getBoundingClientRect().bottom > viewportTop);
    if (visible?.dataset.logSeq) anchor = {
     seq: visible.dataset.logSeq, offset: visible.getBoundingClientRect().top - viewportTop,
    };
   }
   const list = el("div", "log-list");
   for (const [seq, rl, logger, timestamp, message] of projected) {
    const row = el("div", "log-row"), meta = el("div", "log-meta");
    if (seq != null) row.dataset.logSeq = seq;
    const severity = opsSeverity(rl), cls = severity === "ERROR" ? "crit" : severity === "WARN" ? "warn" : "info";
    meta.append(el("span", "pill " + cls, rl), el("span", "mono", logger), el("span", "num", timestamp));
    row.append(meta, el("div", "log-msg", message));
    list.append(row);
   }
   OPS_LOG_SIGNATURES.set(list, signature);
   host.replaceChildren(list);
   if (S.opsAutoScroll) list.scrollTop = list.scrollHeight;
   else if (anchor) {
    const row = Array.from(list.children).find(node => node.dataset.logSeq === anchor.seq);
    if (row) list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top - anchor.offset;
   }
  };
  S.opsLogDraw = draw;
  const nodes = [kpi, restoreCard(), hd, insights, bar, host,
   ...(d.webhooks ? [webhookCard(d.webhooks)] : d.secondaryPending ? [secondaryPanelPlaceholder("webhooks")] : [])];
  // A full REST refresh must preserve the same log viewport as an SSE redraw.
  // Do not detach the native host while replacing the surrounding KPI controls.
  if (host.parentNode === root) {
   const wanted = new Set(nodes);
   for (const child of Array.from(root.children)) if (!wanted.has(child)) child.remove();
   nodes.forEach((node, index) => {
    const current = root.children[index];
    if (current !== node) root.insertBefore(node, current || null);
   });
  } else root.replaceChildren(...nodes);
  draw();
 }
 let latestSettingsData;
 const nsfwRuntimeTest = { running: null, result: null };
 function nsfwRuntimeTestControls() {
  const box = el("div", "nsfw-test-controls"), actions = el("div", "cell-actions");
  const info = el("small", "", "Test with a synthetic image, without enabling detection or processing a video. Pause the queue and let active jobs finish first.");
  box.append(info);
  const test = async (mode) => {
   if (S.settingsBusy || nsfwRuntimeTest.running) return;
   nsfwRuntimeTest.running = mode;
   nsfwRuntimeTest.result = null;
   if (S.view === "settings") renderSettings(latestSettingsData);
   const ctrl = new AbortController();
   let timedOut = false, deadline;
   // The server diagnostic has a bounded 25-second budget. Give the
   // response some network margin, but do not strand the Settings controls
   // indefinitely if a mobile connection or request adapter stalls.
   const stopped = new Promise((_, reject) => {
    deadline = setTimeout(() => {
     timedOut = true;
     ctrl.abort();
     reject(new Error("Runtime test timed out"));
    }, 35000);
   });
   try {
    const result = await Promise.race([req("/api/settings/nsfw-test", { mode }, ctrl.signal), stopped]);
    nsfwRuntimeTest.result = { mode, ...result };
   } catch (err) {
    nsfwRuntimeTest.result = timedOut ? { mode, status: "timeout" }
     : { mode, status: "failed", error: err.message || "Request failed" };
   } finally {
    clearTimeout(deadline);
    nsfwRuntimeTest.running = null;
    if (S.view === "settings") renderSettings(latestSettingsData);
   }
  };
  for (const mode of ["balanced", "thorough"]) {
   const b = btn("Test " + titleCase(mode), () => test(mode), "btn xs ghost");
   b.disabled = Boolean(nsfwRuntimeTest.running || S.settingsBusy);
   actions.append(b);
  }
  box.append(actions);
  if (nsfwRuntimeTest.running) {
   const running = el("small", "kpi-meta", `Testing ${titleCase(nsfwRuntimeTest.running)}…`);
   running.setAttribute("role", "status");
   box.append(running);
  } else if (nsfwRuntimeTest.result) {
   const r = nsfwRuntimeTest.result;
   const messages = {
    ready: `Runtime ready · synthetic inference succeeded (${r.cap_mib ?? "—"} MiB cap).`,
    busy: "Pause the queue and wait for active jobs to finish before testing.",
    memory: "Not enough confirmed memory headroom. No test was started.",
    runtime_missing: "ONNX Runtime is unavailable.",
    cache_unavailable: "The model cache could not be prepared. Try again later.",
    incomplete: "The runtime returned no usable inference result.",
    timeout: "The test exceeded its time budget.",
    failed: r.error || `Runtime test failed (${r.reason || "unknown"} · ${r.stage || "unknown"} · ${r.error_kind || "unknown"}). See Ops logs.`
   };
   const result = el("small", r.status === "ready" ? "pill ok" : "pill warn", `${titleCase(r.mode)}: ${messages[r.status] || "Test incomplete."}`);
   result.setAttribute("role", "status");
   box.append(result);
  }
  return box;
 }
 function renderSettings(d, focusCategory = null) {
  latestSettingsData = d;
  $("view-actions").replaceChildren();
  const saveSettings = async (path, payload, message) => {
   if (S.settingsBusy) return;
   S.settingsBusy = true;
   try {
    renderSettings(d);
    await req(path, payload);
    S.pending = {};
    toast(message, "ok");
    await refresh();
   } finally {
    S.settingsBusy = false;
    if (S.view === "settings") renderSettings(latestSettingsData);
   }
  };
  const vals = {...(d.values || {}), ...DASHBOARD_PRIVACY}, choices = d.choices || {}, limits = d.limits || {}, profiles = d.profiles || [], details = d.profile_details || {};
  const seen = new Set();
  const groups = GROUPS.map((g) => {
   const keys = g.keys.filter((k) => Object.prototype.hasOwnProperty.call(vals, k));
   keys.forEach((k) => seen.add(k));
   return { ...g, keys };
  });
  const extra = Object.keys(vals).filter((k) => !seen.has(k));
  if (extra.length) groups[0].keys.push(...extra);
  const tabs = el("div", "subtabs"), categoryButtons = new Map();
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "Settings categories");
  const categoryLabel = g => {
   const dirty = g.keys.some((k) => Object.prototype.hasOwnProperty.call(S.pending, k));
   return `${g.label} (${g.keys.length})${dirty ? " •" : ""}`;
  };
  for (const g of groups) {
   const b = el("button", "subtab", categoryLabel(g));
   b.type = "button"; b.setAttribute("aria-pressed", String(S.setCat === g.id));
   b.addEventListener("click", () => { S.setCat = g.id; renderSettings(d, g.id); });
   categoryButtons.set(g.id, b);
   tabs.append(b);
  }
  const syncCategoryBadges = () => {
   for (const g of groups) {
    const b = categoryButtons.get(g.id), label = categoryLabel(g);
    if (b.textContent !== label) b.textContent = label;
   }
  };
  const bar = el("div", "toolbar"), sr = el("input", "grow");
  sr.type = "search"; sr.placeholder = "Filter settings by name…"; sr.value = S.setSearch;
  sr.setAttribute("aria-label", "Filter settings by name");
  bar.append(sr);
  const profHost = el("div");
  const syncProfileVisibility = () => {
   profHost.hidden = S.setCat !== "general" || Boolean(S.setSearch.trim());
  };
  if (S.setCat === "general") {
   const ph = el("div", "section-head"); ph.append(el("h2", "", "Preset Profiles"));
   const pg = el("div", "profile-grid");
   for (const nm of profiles) {
    const card = el("article", "card profile-card"), tags = el("div", "profile-tags");
    const ent = Object.entries(details[nm] || {});
    if (!ent.length) tags.append(el("span", "pill", "Resets intelligence toggles to safe defaults"));
    else {
     for (const [k, v] of ent.slice(0, 6)) tags.append(el("span", "pill mono", `${k}=${v}`));
     if (ent.length > 6) tags.append(el("span", "pill", `+${ent.length - 6} more`));
    }
    card.append(el("strong", "", titleCase(nm)), tags, btn("Apply Profile", async () => {
     if (S.settingsBusy) return;
     const unsaved = Object.keys(S.pending).length;
     const discard = unsaved ? ` This will discard ${unsaved} unsaved change(s) if the profile is applied successfully.` : "";
     if (await confirmDialog({ title: `Apply "${titleCase(nm)}"?`, body: "Updates profile-managed settings to this profile's tuned values." + discard, confirmText: "Apply" })) {
      await saveSettings("/api/settings/profile", { profile: nm }, `Applied ${titleCase(nm)}`);
     }
    }, "btn sm primary"));
    pg.append(card);
   }
   profHost.append(ph, pg);
  }
  const fHost = el("div"), uHost = el("div");
  const drawUnsaved = () => {
   syncCategoryBadges();
   const n = Object.keys(S.pending).length;
   if (S.settingsBusy) {
    const status = el("div", "unsaved-bar", "Saving settings…");
    status.setAttribute("role", "status");
    uHost.replaceChildren(status);
    return;
   }
   if (!n) { uHost.replaceChildren(); return; }
   const ub = el("div", "unsaved-bar"), acts = el("div", "cell-actions");
   acts.append(
    btn("Discard", () => { S.pending = {}; renderSettings(d); }, "btn sm ghost"),
    btn("Save Changes", async () => {
     const payload = { ...S.pending };
     await saveSettings("/api/settings", payload, `Saved ${Object.keys(payload).length} setting(s)`);
    }, "btn sm primary")
   );
   ub.append(el("strong", "", `${n} unsaved change${n === 1 ? "" : "s"}`), acts);
   uHost.replaceChildren(ub);
  };
  const drawFields = () => {
   const q = S.setSearch.trim().toLowerCase();
   const grp = groups.find((g) => g.id === S.setCat) || groups[0];
   const keys = q ? Object.keys(vals).filter((k) => `${k} ${titleCase(k)} ${DASHBOARD_PRIVACY_SETTINGS[k]?.[0] || ""}`.toLowerCase().includes(q)) : grp.keys;
   if (!keys.length) { fHost.replaceChildren(el("div", "empty-state", "No settings match your filter.")); return; }
   const list = el("div", "setting-list");
   for (const k of keys) {
    const orig = vals[k], isD = Object.prototype.hasOwnProperty.call(S.pending, k), cur = isD ? S.pending[k] : orig;
    const row = el("div", "setting-row" + (isD ? " dirty" : "")), info = el("div", "setting-info"), ctrl = el("div", "setting-ctrl");
    const lim = limits[k];
    const sourceLabel = PREVIEW_SOURCE_SETTINGS[k];
    const localSetting = DASHBOARD_PRIVACY_SETTINGS[k];
    const fieldId = "setting-" + encodeURIComponent(k);
    const label = el("label", "", localSetting?.[0] || (k === "nsfw_visual_mode" ? "NSFW visual detection" : sourceLabel || titleCase(k)));
    label.setAttribute("for", fieldId);
    const help = localSetting ? el("small", "", localSetting[1]) : sourceLabel
     ? el("small", "", "Defaults to the original. Uses the delivered video if the original is no longer available.")
     : k === "nsfw_visual_mode"
      ? el("small", "", "Requires Content Classifier Detect Only or Auto Tune. Balanced: 8 frames; Thorough: 16 with a higher-capacity model. Skips under memory or time pressure; media stays on this server.")
      : el("small", "mono", lim ? `${k} · range ${lim.min}–${lim.max}` : choices[k] ? `${k} · ${choices[k].join(" | ")}` : k);
    help.setAttribute("id", fieldId + "-help");
    info.append(label, help);
    const attachControl = control => {
     control.setAttribute("id", fieldId);
     control.setAttribute("aria-describedby", fieldId + "-help");
     ctrl.append(control);
    };
    if (k === "nsfw_visual_mode") info.append(nsfwRuntimeTestControls());
    const setV = (nv) => {
     if (S.settingsBusy) return;
     if (localSetting) {
      setDashboardPrivacy(k, nv);
      vals[k] = Boolean(nv);
      return;
     }
     const wasDirty = Object.prototype.hasOwnProperty.call(S.pending, k);
     if (nv === orig) delete S.pending[k]; else S.pending[k] = nv;
     const dirty = Object.prototype.hasOwnProperty.call(S.pending, k);
     if (wasDirty !== dirty) {
      row.className = "setting-row" + (dirty ? " dirty" : "");
      drawUnsaved();
     }
    };
    if (choices[k]) {
     const s = el("select");
     for (const o of choices[k]) s.add(new Option((sourceLabel && PREVIEW_SOURCE_OPTIONS[o]) || titleCase(o), o));
     s.value = String(cur); s.addEventListener("change", () => setV(s.value)); attachControl(s);
    } else if (typeof orig === "boolean") {
     const cb = el("input"); cb.type = "checkbox"; cb.checked = Boolean(cur);
     cb.addEventListener("change", () => setV(cb.checked)); attachControl(cb);
    } else if (typeof orig === "number") {
     const inp = el("input"); inp.type = "number"; inp.step = "any"; inp.value = String(cur);
     if (lim) { inp.min = String(k === "prefetch_max_ram_pct" ? 0 : lim.min); inp.max = String(lim.max); }
     const capture = () => {
      if (inp.value.trim() === "") { setV(""); return; }
      const p = Number(inp.value);
      setV(Number.isFinite(p) ? p : inp.value);
     };
     inp.addEventListener("input", capture);
     inp.addEventListener("change", capture);
     attachControl(inp);
    } else {
     const inp = el("input"); inp.type = "text"; inp.value = String(cur ?? "");
     const capture = () => setV(inp.value);
     inp.addEventListener("input", capture);
     inp.addEventListener("change", capture);
     attachControl(inp);
    }
    row.append(info, ctrl); list.append(row);
   }
   fHost.replaceChildren(list);
  };
  sr.addEventListener("input", () => {
   S.setSearch = sr.value;
   syncProfileVisibility();
   drawFields();
  });
  syncProfileVisibility();
  drawFields(); drawUnsaved();
  const root = $("view-root");
  root.replaceChildren(tabs, bar, profHost, fHost, uHost);
  if (focusCategory) categoryButtons.get(focusCategory)?.focus?.({ preventScroll: true });
  if (S.settingsBusy) {
   for (const control of root.querySelectorAll("button, input, select")) control.disabled = true;
  }
 }
 // Polling & Lifecycle
 const RENDERERS = { overview: renderOverview, live: renderLive, queue: renderQueue, presets: renderPresets, autorules: renderAutorules, rss: renderRss, history: renderHistory, quarantine: renderQuarantine, ops: renderOps, settings: renderSettings };
 const historyQueryParams = (includePage = true) => {
  const p = new URLSearchParams({ sort: S.hist.sort });
  if (includePage) p.set("page", String(S.hist.page));
  for (const k of ["q", "preset", "codec", "category"]) if (S.hist[k].trim()) p.set(k, S.hist[k].trim());
  return p;
 };
 const endpoint = () => {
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
 async function refresh(conditionalQueue = false) {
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
   const freshStream = hasFreshStreamOverview();
   // Only quiet background queue polls may skip the renderer. Navigation,
   // mutation and explicit refresh always retrieve a complete queue view.
   const queueToken = view === "queue" && conditionalQueue === true && !S.pendingViewScroll
    ? S.queueSnapshotToken : null;
   const path = endpoint();
   const primaryRequest = reqSnapshot(queueToken ? path + "?since=" + encodeURIComponent(queueToken) : path, ctrl.signal);
   const chromeRequest = primaryOverview || freshStream ? Promise.resolve() :
    reqSnapshot("/api/overview", ctrl.signal).then(ov => {
     if (ov && S.seq === id && !ctrl.signal.aborted && S.sseOverviewVersion === streamVersion) updateChrome(ov);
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
   if (!queueUnchanged && (!primaryOverview || !newerStream)) {
    // Ops can receive new log entries while its full snapshot is in flight.
    // Keep the current streamed ring instead of erasing those entries with
    // an older REST response (which the live stream would not replay).
    const renderData = view === "ops" && S.sseLogsVersion !== logStreamVersion
     ? { ...data, logs: S.liveLogs } : data;
    (RENDERERS[view] || renderOverview)(renderData);
    deferredScroll = restoreNavigationScroll(view);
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
 syncNav();
 connectSSE();
 refresh();
})();
