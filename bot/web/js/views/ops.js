import { circuitPanel } from "./cockpit.js";
import { mutate } from "../api.js";
import { svgSpark } from "../charts.js";
import { refresh, secondaryPanelPlaceholder } from "../router.js";
import { DASHBOARD_PRIVACY, S, dashboardPrivacyText } from "../store.js";
import { $, btn, confirmDialog, el, field, fmtDur, fmtNum, fmtTime, kpiCard, makeTable, titleCase, toast, tone } from "../ui.js";
import { restoreCard, sessions } from "./settings.js";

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
 card.append(trends, pills, el("p", "kpi-meta", "Coverage: samples / completed jobs. GB uses measured file sizes; speed excludes remuxes and unmeasured timings."));
 for (const [label, rows] of [["Preset", data.presets], ["Codec", data.codecs]]) {
  if (!rows.length) continue;
  const table = makeTable([label, "Jobs", "Saved", "GB", "Speed", "SSIM", "Success", "Quarantined", "Score"], rows.map(r => {
   const tr = el("tr");
   const withCoverage = (amount, samples) => Number.isInteger(samples) && Number.isInteger(r.completed)
    ? `${amount} (${samples}/${r.completed})` : amount;
   for (const cell of [r.name, r.jobs, withCoverage(fmtNum(r.avg_saved_pct, "%", 1), r.savings_samples), withCoverage(fmtNum(r.saved_gb), r.measured_size_jobs), withCoverage(fmtNum(r.speed_samples === 0 ? null : r.avg_speed, "×"), r.speed_samples), fmtNum(r.avg_ssim, "", 3), fmtNum(r.success_rate, "%", 1), fmtNum(r.quarantine_rate, "%", 1), fmtNum(r.efficiency, "", 1)]) tr.append(el("td", "num", cell));
   return tr;
  }));
  table.dataset.analyticsTable = label;
  card.append(table);
 }
 return card;
}

const QUARANTINE_RENDER_SIGNATURES = new WeakMap();
function renderQuarantine(d) {
 const root = $("view-root"), actions = $("view-actions");
 const items = d.items || [];
 const eligibleCount = items.filter(it => it.source_access_blocked !== true).length;
 const blockedCount = items.length - eligibleCount;
 // Include the revision used by every mutation handler even if the visible
 // rows match. Keep native controls (including busy/focus state) mounted
 // only when both the projected data and the actual current view match.
 const signature = JSON.stringify([d.revision, items.map(it => [
  it.id, it.name, it.timestamp, it.error_group, it.reason, it.count, it.error_message,
  it.recovery_category, it.recovery_action, it.source_access_blocked
 ])]);
 const previous = QUARANTINE_RENDER_SIGNATURES.get(root.children[0]);
 if (previous?.signature === signature && root.children.length === 1 &&
     actions.children.length === 2 && actions.children[0] === previous.replay &&
     actions.children[1] === previous.clear) return;
 const tableScrollLeft = root.querySelector(":scope > .table-wrap")?.scrollLeft || 0;
 const rAll = btn(`${blockedCount ? "Replay Eligible" : "Replay All"} (${eligibleCount})`, async () => {
  if (!eligibleCount) return;
  const body = blockedCount
   ? `Requeue up to ${eligibleCount} eligible job(s)? ${blockedCount} source-access blocked job(s) will remain held.`
   : `Requeue all ${items.length} held job(s)?`;
  if (!(await confirmDialog({ title: blockedCount ? "Replay eligible quarantined jobs?" : "Replay all quarantined jobs?", body, confirmText: blockedCount ? "Replay Eligible" : "Replay All" }))) return;
  const res = await mutate("/api/quarantine/replay_all", { revision: d.revision, confirm: true });
  toast(res.message || "Replayed quarantined jobs", "ok");
 }, "btn sm primary");
 const cAll = btn("Clear All", async () => {
  if (!(await confirmDialog({ title: "Clear all quarantined jobs?", body: `Permanently drop all ${items.length} held job(s)?`, confirmText: "Clear All", danger: true }))) return;
  const res = await mutate("/api/quarantine/clear_all", { revision: d.revision, confirm: true });
  toast(res.message || "Cleared quarantine", "ok");
 }, "btn sm danger");
 rAll.disabled = !eligibleCount; cAll.disabled = !items.length;
 actions.replaceChildren(rAll, cAll);
 if (!items.length) {
  const empty = el("div", "empty-state", "Quarantine is empty — no permanently held jobs.");
  root.replaceChildren(empty);
  QUARANTINE_RENDER_SIGNATURES.set(empty, {signature, replay:rAll, clear:cAll});
  return;
 }
 root.replaceChildren(makeTable(["Job", "Error Group", "Count", "Last Error", "Actions"], items.map((it) => {
  const tr = el("tr"), nm = el("td", "cell-name"), gp = el("td"), act = el("td"), bx = el("div", "cell-actions");
  nm.append(el("div", "", it.name));
  if (it.timestamp) nm.append(el("div", "kpi-meta num", fmtTime(it.timestamp)));
  const grp = it.error_group || it.reason || "Other";
  gp.append(el("span", "pill " + (["OOM", "Corrupt", "Storage"].includes(grp) ? "crit" : "warn"), grp));
  if (it.recovery_category) gp.append(el("div", "kpi-meta", it.recovery_category));
  if (it.recovery_action) gp.append(el("div", "", it.recovery_action));
  const blocked = it.source_access_blocked === true;
  const replay = btn(blocked ? "Source blocked" : "Replay", async () => {
   if (blocked) return;
   const res = await mutate("/api/quarantine/replay", { id: it.id, revision: d.revision });
   toast(res.message || "Requeued", "ok");
  }, "btn xs primary");
  replay.disabled = blocked;
  if (blocked) replay.setAttribute("title", "Source access required; record retained. Add an authorized public replacement or local file.");
  bx.append(
   replay,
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
 if (table) {
  table.scrollLeft = tableScrollLeft;
  QUARANTINE_RENDER_SIGNATURES.set(table, {signature, replay:rAll, clear:cAll});
 }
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
const OPS_ERROR_RING = new WeakMap();
const OPS_HOST_HEALTH = new WeakMap();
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
function errorRingPanel(d, root) {
 const panel = root.querySelector(".ops-error-ring") || el("details", "card ops-error-ring");
 let state = OPS_ERROR_RING.get(panel);
 if (!state) {
  const summary = el("summary", "ops-error-summary");
  const help = el("p", "kpi-meta", "Separate warning/error snapshot from the last full Operations refresh. Older issues may no longer appear in the live log tail.");
  const refreshBtn = btn("Refresh snapshot", () => refresh(), "btn sm");
  const list = el("div", "ops-error-list");
  panel.append(summary, help, refreshBtn, list);
  state = {summary, list, signature: null};
  OPS_ERROR_RING.set(panel, state);
 }
 // The existing Operations snapshot includes up to 50 entries, newest first.
 // Do not derive a history from the smaller live tail or request more data.
 const available = Array.isArray(d.errors);
 const records = available ? d.errors.filter(r => r && typeof r === "object").slice(0, 50) : [];
 const projected = records.map(rec => [
  String(rec.level || "WARNING").toUpperCase(),
  dashboardPrivacyText(rec.logger || "bot", false, DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges),
  fmtTime(rec.ts),
  dashboardPrivacyText(rec.message || "", DASHBOARD_PRIVACY.dashboard_hide_filenames, DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges),
 ]);
 const total = Number.isSafeInteger(d.error_count) && d.error_count >= records.length ? d.error_count : null;
 const count = !available ? "unavailable" : total == null ? `${records.length} entries` : `${records.length} of ${total} entries`;
 const label = `Recent Error Ring · ${count}`;
 if (state.summary.textContent !== label) state.summary.textContent = label;
 const signature = JSON.stringify([available, projected]);
 if (state.signature !== signature) {
  state.signature = signature;
  state.list.replaceChildren(...(projected.length ? projected.map(([level, logger, time, message]) => {
   const row = el("div", "ops-error-row"), meta = el("div", "log-meta");
   meta.append(el("span", "pill " + (opsSeverity(level) === "ERROR" ? "crit" : "warn"), level), el("span", "mono", logger), el("span", "num", time));
   row.append(meta, el("div", "log-msg", message));
   return row;
  }) : [el("p", "kpi-meta", available ? "No warnings or errors in this snapshot." : "Error ring details unavailable in this snapshot.")]));
 }
 return panel;
}
function hostHealthCard(hostHealth, root) {
 const card = root?.querySelector(".ops-host-health") || el("section", "card spacer-bot ops-host-health");
 const hosts = Array.isArray(hostHealth?.hosts) ? hostHealth.hosts : [];
 const totalEvents = Number.isSafeInteger(hostHealth?.event_count) ? hostHealth.event_count : 0;
 const cap = Number.isSafeInteger(hostHealth?.max_events) ? hostHealth.max_events : 200;
 const signature = JSON.stringify([totalEvents, cap, hosts.map(row => [row.host, row.success_count, row.attempts, row.success_rate_pct, row.avg_speed_mbs, row.max_speed_mbs, row.last_mode, row.top_error_category, row.last_seen_ts ? fmtTime(row.last_seen_ts) : "—"])]);
 if (OPS_HOST_HEALTH.get(card) === signature) return card;
 const scrollLeft = card.querySelector(".table-wrap")?.scrollLeft || 0;
 const head = el("div", "card-label");
 head.append(el("span", "", "Host Speed & Health"), el("span", "pill num", `${totalEvents}/${cap} events`));
 OPS_HOST_HEALTH.set(card, signature);
 if (!hosts.length) {
  card.replaceChildren(head, el("p", "kpi-meta", "No download telemetry recorded yet."));
  return card;
 }
 const table = makeTable(
  ["Host", "Attempts", "Success", "Avg Speed", "Max Speed", "Mode", "Top Error", "Last Seen"],
  hosts.map((row) => {
   const tr = el("tr");
   const rate = Number.isFinite(Number(row.success_rate_pct)) ? Number(row.success_rate_pct) : 0;
   const rateCell = el("td", "num");
   rateCell.append(el("span", "pill " + (rate >= 90 ? "ok" : rate >= 60 ? "warn" : "crit"), `${rate.toFixed(1)}%`));
   const avgSpd = Number(row.avg_speed_mbs || 0);
   const maxSpd = Number(row.max_speed_mbs || 0);
   tr.append(
    el("td", "mono", String(row.host || "unknown")),
    el("td", "num", `${row.success_count ?? 0}/${row.attempts ?? 0}`),
    rateCell,
    el("td", "num", avgSpd > 0 ? `${avgSpd.toFixed(2)} MB/s` : "—"),
    el("td", "num", maxSpd > 0 ? `${maxSpd.toFixed(2)} MB/s` : "—"),
    el("td", "mono", String(row.last_mode || "—")),
    el("td", "mono", String(row.top_error_category || "—")),
    el("td", "num", row.last_seen_ts ? fmtTime(row.last_seen_ts) : "—"),
   );
   return tr;
  }),
 );
 card.replaceChildren(head, table);
 table.scrollLeft = scrollLeft;
 return card;
}
function renderOps(d) {
 const root = $("view-root");
 if (Array.isArray(d.logs)) S.liveLogs = d.logs.slice(-250);
 const actionRoot = $("view-actions");
 // The backup and cleanup buttons stay disabled while their asynchronous
 // handlers run. A poll must not replace them with fresh enabled controls.
 // Navigation clears view-actions, so the next Ops visit mounts a new header.
 if (!actionRoot.querySelector(".ops-backup-download")) {
  actionRoot.replaceChildren(
   btn("Sessions", sessions, "btn sm"),
   btn("Download .json.gz Backup", downloadBackup, "btn sm primary ops-backup-download"),
   btn("Run Safe Cleanup", async () => {
    if (!(await confirmDialog({ title: "Run safe workspace cleanup?", body: "Removes stale orphan files (>1h) from inactive workspace/temp directories. Active jobs and SQLite files are protected.", confirmText: "Run cleanup" }))) return;
    const res = await mutate("/api/ops/cleanup", {});
    toast(`Removed ${res.files_removed || 0} file(s), reclaimed ${fmtNum(res.reclaimed_mb, " MB", 2)}`, "ok");
   }, "btn sm")
  );
 }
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
 // The heading contains native action buttons. Polling must update the
 // count without replacing a focused or in-flight control.
 let hd = root.querySelector(".ops-log-heading");
 let logTitle;
 if (hd) {
  logTitle = hd.querySelector(".ops-log-title");
 } else {
  hd = el("div", "section-head ops-log-heading");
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
  logTitle = el("h2", "ops-log-title");
  hd.append(logTitle, acts);
 }

 let bar = root.querySelector(".ops-log-filters");
 if (!bar) {
  // Keep native input, caret, focus and mobile keyboard during full polling.
  bar = el("div", "toolbar ops-log-filters");
  const sr = el("input", "grow");
  sr.type = "search"; sr.placeholder = "Filter logs (quote an exact phrase)…"; sr.value = S.opsSearch;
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
  bar.append(sr, lvlSel, autoLbl, el("span", "kpi-meta ops-log-match-count"));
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
  const terms = Array.from(S.opsSearch.toLowerCase().matchAll(/"([^"]+)"|(\S+)/g), match => match[1] ?? match[2]);
  const lv = S.opsLevel;
  const src = S.liveLogs;
  const titleText = `Live Bot Log Tail (${src.length})`;
  if (logTitle.textContent !== titleText) logTitle.textContent = titleText;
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
  // No search means no searchable-text allocation. The ALL view can
  // project the existing read-only tail directly instead of copying it.
  const rows = lv === "ALL" && !terms.length ? src : src.filter((r) => {
   const rl = String(r.level || "INFO").toUpperCase(), severity = opsSeverity(rl);
   if (lv === "ISSUES" && severity !== "WARN" && severity !== "ERROR") return false;
   if (lv !== "ALL" && lv !== "ISSUES" && severity !== lv) return false;
   if (!terms.length) return true;
   const searchable = `${rl} ${r.logger} ${r.message}`.toLowerCase();
   return terms.every(term => searchable.includes(term));
  });
  const matchCount = bar.querySelector(".ops-log-match-count");
  const countText = `Showing ${rows.length} of ${src.length} entries`;
  if (matchCount && matchCount.textContent !== countText) matchCount.textContent = countText;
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
 // Keep the backup picker and busy preview button mounted across polling.
 // A native file input cannot be repopulated after replacing its DOM node.
 const restore = root.querySelector(".ops-restore-card") || restoreCard();
 const operations = el("details", "card");
 operations.append(el("summary", "", "Operations audit trail"));
 const events = d.operations_audit || [];
 if (!events.length) operations.append(el("p", "kpi-meta", "No operations recorded in this worker session."));
 for (const row of events) {
  const target = Number.isInteger(row.count) ? ` · ${row.count} jobs` : "";
  operations.append(el("div", "kpi-meta mono",
   `${fmtTime(row.timestamp)} · ${row.role} · ${row.actor} · ${row.summary}${target}`));
 }
 const audit = el("details", "card");
 audit.append(el("summary", "", "Recent dashboard changes"));
 for (const row of (d.audit || []).slice(0, 100)) {
  audit.append(el("div", "kpi-meta mono", [fmtTime(row.timestamp),row.role,row.actor,row.action,row.target,row.status].join(" · ")));
 }
 const recovery = el("section", "card recovery-playbooks");
 recovery.append(el("h2", "", "Recovery Control Center"));
 const failedStore = d.failure_store;
 if (failedStore && Number.isInteger(failedStore.total)) {
  const visible = (d.recent_failures || []).length;
  const auth = failedStore.by_recovery_category?.auth_or_policy || 0;
  recovery.append(el("p", "kpi-meta",
   `Stored failure records: ${failedStore.total} · Source authorization/policy: ${auth} · Showing ${visible} of ${failedStore.actionable} actionable records`));
  if (failedStore.excluded) recovery.append(el("p", "kpi-meta",
   `${failedStore.excluded} cancelled, shutdown or invalid record(s) are excluded from these playbooks.`));
 }
 for (const failure of d.recent_failures || []) {
  const row = el("div", "log-row");
  row.append(el("strong", "", failure.name), el("span", "pill warn", failure.recovery_category),
   el("p", "kpi-meta", failure.recovery_action));
  recovery.append(row);
 }
 const nodes = [kpi, ...((d.failure_store?.total || d.recent_failures?.length) ? [recovery] : []), operations, ...(d.audit?.length ? [audit] : []), ...(d.host_health?.circuits?.length ? [circuitPanel(d.host_health.circuits, true)] : []), hostHealthCard(d.host_health, root), restore, hd, insights, bar, host, errorRingPanel(d, root),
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

export { webhookCard, analyticsCard, renderQuarantine, downloadBackup, OPS_LOG_SIGNATURES, OPS_LOG_INSIGHTS, opsSeverity, opsLogSummary, hostHealthCard, renderOps };
