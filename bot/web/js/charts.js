import { $, el, safePct, svg, tone } from "./ui.js";

const svgGauge = (pct) => {
 const val = safePct(pct), unknown = pct == null, r = 24, c = 2 * Math.PI * r;
 const s = svg("svg", { viewBox: "0 0 64 64", class: "gauge-svg", role: "img", "aria-label": unknown ? "Usage unavailable" : `${val.toFixed(1)}%` });
 s.append(svg("circle", { cx: 32, cy: 32, r, class: "gauge-track" }));
 if (!unknown) s.append(svg("circle", { cx: 32, cy: 32, r, class: "gauge-arc " + tone(val), "stroke-dasharray": c.toFixed(2), "stroke-dashoffset": (c * (1 - val / 100)).toFixed(2) }));
 const tx = svg("text", { x: 32, y: 32, class: "gauge-txt num" });
 tx.textContent = unknown ? "—" : Math.round(val) + "%";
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
  old.fill = fill; old.labels = labels; old.bar = bar; old.estimated = estimated;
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
 // Leave room for the largest negative bar's value above the date row.
 const W = 560, H = 168, top = 20, bot = 130, plotH = bot - top;
 const values = rows.map(d => { const n = Number(d?.saved_gb); return Number.isFinite(n) ? n : 0; });
 const maxGB = Math.max(0.1, ...values), minGB = Math.min(0, ...values), span = maxGB - minGB;
 const zeroY = top + (maxGB / span) * plotH;
 // The API supplies thousandths of a GB. Do not round a measured 1 MB
 // saving or growth to zero, or hide the exact values behind hover alone.
 const describeDay = (d, gb) => {
  const amount = gb !== 0 && Math.abs(gb) < 0.001 ? String(gb) : gb.toFixed(3).replace(/(\.\d{2})0$/, "$1");
  const detail = gb < 0 ? `${amount} GB net savings (output grew)` : `${amount} GB saved`;
  return `${d?.date || ""}: ${detail} (${d?.jobs || 0} job${d?.jobs === 1 ? "" : "s"})`;
 };
 const descriptions = rows.map((d, i) => describeDay(d, values[i]));
 const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart-svg", role: "img", "aria-label": "14-day net savings in GB; negative values mean output grew. " + descriptions.join("; ") });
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
  tip.textContent = descriptions[i];
  rect.append(tip);
  s.append(rect);
  if (gb !== 0) {
   const vt = svg("text", { x: (x + barW / 2).toFixed(1), y: (gb < 0 ? y + bh + 11 : y - 5).toFixed(1), class: "chart-val num" });
   vt.textContent = Math.abs(gb) < 0.001 ? (gb < 0 ? "−<0.001" : "<0.001")
    : Math.abs(gb) < 0.1 ? gb.toFixed(3).replace(/0+$/, "")
    : Math.abs(gb) >= 10 ? gb.toFixed(0) : gb.toFixed(1);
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

export { svgGauge, svgSpark, svgBar, PROGRESS_MOTION, stopProgressMotion, clearProgressMotion, paintConfirmedProgress, progressIdentity, svgDailyChart };
