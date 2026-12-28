import { mutate } from "../api.js";
import { svgSpark } from "../charts.js";
import { DASHBOARD_PRIVACY } from "../store.js";
import { btn, el, fmtBytes } from "../ui.js";

const samples = [[], [], []];

function circuitPanel(circuits, admin) {
 const panel = el("div", "cockpit-hosts");
 for (const row of circuits || []) {
  const label = DASHBOARD_PRIVACY.dashboard_hide_filenames ? "Source host" : row.host;
  const text = [label, row.state, row.reason, row.cooldown_s ? row.cooldown_s + "s" : ""].filter(Boolean).join(" · ");
  const pill = el("span", "pill " + (row.state === "OPEN" ? "crit" : "warn"), text);
  if (admin) pill.append(btn("Reset", () => mutate("/api/ops/host_health/reset", {host: row.host}, "Circuit reset"), "btn xs"));
  panel.append(pill);
 }
 return panel;
}

function cockpit(root, data) {
 let node = root.querySelector(":scope > .cockpit");
 if (!node) {
  node = el("section", "card cockpit");
  node.setAttribute("aria-label", "Live encoder telemetry");
  node.append(el("div", "cockpit-stats"), el("div", "cockpit-plots"));
 }
 const [stats, plots] = node.children;
 const enc = data.stages?.encode || (data.active_job?.stage === "encode" && data.active_job);
 const ram = enc?.ram || {}, stat = data.memory?.stat || {};
 const state = ram.ram_governor_state || data.governor;
 const cooldown = data.oom_cooldown_s ?? ram.ram_oom_cooldown_s;
 const badges = [
  ram.ram_launch_tier || (enc ? "Encoding" : "Idle"),
  state, "Anon " + fmtBytes(stat.anon), "File cache " + fmtBytes(stat.file),
  "Threads " + (ram.ram_effective_threads ?? "–"), "Pools " + (ram.ram_pools ?? "–"),
  "Frame threads " + (ram.ram_frame_threads ?? "–"),
  ram.ram_shm_staged ? "/dev/shm active" : "/dev/shm idle",
  cooldown ? "OOM cooldown " + cooldown + "s" : "OOM cooldown off",
 ];
 const key = JSON.stringify([badges, data.circuits, data.can_admin]);
 if (node.dataset.snapshot !== key) {
  stats.replaceChildren(...badges.map((v, i) => el("span", "pill " +
    (v === "PRESSURE" || (i === 8 && cooldown) ? "crit" : i < 2 ? "info" : ""), v)));
  node.querySelector(".cockpit-hosts")?.remove();
  if (data.circuits?.length) node.append(circuitPanel(data.circuits, data.can_admin !== false));
  node.dataset.snapshot = key;
 }
 const metrics = [["FPS", enc?.fps], ["CPU", data.cpu_pct], ["RAM", data.memory?.pct]];
 plots.replaceChildren(...metrics.map(([label, value], i) => {
  const ring = samples[i];
  if (Number.isFinite(value)) {
   ring.push(value);
   if (ring.length > 60) ring.shift();
  }
  const trace = el("div", "kpi-meta num", label + "  " + (Number.isFinite(value) ? value.toFixed(1) + (i ? "%" : "") : "–"));
  trace.append(svgSpark(ring, value));
  return trace;
 }));
 return node;
}
export { cockpit, circuitPanel };
