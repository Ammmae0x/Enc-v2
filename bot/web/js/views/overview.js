import { cockpit } from "./cockpit.js";
import { mutate } from "../api.js";
import { paintConfirmedProgress, progressIdentity, stopProgressMotion, svgBar, svgDailyChart, svgGauge, svgSpark } from "../charts.js";
import { badges, go, refresh, schedulePoll, updateChrome } from "../router.js";
import { S } from "../store.js";
import { $, btn, confirmDialog, diskDisplayMetrics, el, fmtBytes, fmtDur, fmtNum, ramUsagePct, titleCase, toast } from "../ui.js";
import { compareFrames } from "./studio.js";

function nsfwScanLabel(scan) {
 if (!scan) return null;
 const maximum = scan.mode === "balanced" ? 8 : scan.mode === "thorough" ? 16 : 0;
 const partial = ["flagged", "unavailable"].includes(scan.status) && Number.isInteger(scan.planned) && scan.samples < scan.planned && scan.planned <= maximum;
 const zeroIncomplete = scan.samples === 0 && partial && scan.status === "unavailable" && scan.reason === "incomplete";
 const frames = Number.isInteger(scan.samples) && (scan.samples > 0 || zeroIncomplete) && scan.samples <= 16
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
function av1FallbackLabel(trial, codec) {
 if (codec !== "libx265" || !trial || typeof trial !== "object") return null;
 if (trial.fallback === "ladder") return "HEVC fallback · multi-resolution ladder";
 if (trial.fallback === "late_recipe_not_qualified") return "HEVC fallback · final recipe outside measured scope";
 if (trial.fallback !== "source_not_qualified") return null;
 const reasons = {
  profile_unavailable:"source profile unavailable",geometry:"resolution or geometry outside measured scope",
  codec:"source codec outside measured scope",pixel_format_or_depth:"pixel format or bit depth outside measured scope",
  frame_rate:"frame rate outside measured scope",nominal_frame_rate:"nominal frame rate outside measured scope",
  rotation:"source rotation",hdr:"HDR source",field_order:"field order outside measured scope",
  aspect_ratio:"sample aspect ratio outside measured scope",stream_layout_or_recipe:"stream layout or recipe outside measured scope",
  cadence_scope:"cadence outside measured scope"
 };
 const reason = typeof trial.reason === "string" && Object.hasOwn(reasons, trial.reason) ? reasons[trial.reason] : "source not qualified";
 return "HEVC fallback · " + reason;
}
function measuredProgress(value) {
 if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return null;
 const pct = Number(value);
 return Number.isFinite(pct) && pct >= 0 && pct <= 100 ? pct : null;
}
function activeJobSizeLabel(job) {
 // A missing/zero prediction is not a zero-byte encoded file.
 const mediaSize = value => {
  if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return null;
  const size = Number(value);
  if (!Number.isFinite(size) || size <= 0) return null;
  return size < 0.05 ? "<0.1 MiB" : fmtNum(size, " MiB", 1);
 };
 const inputSize = mediaSize(job.input_mb), estimatedSize = mediaSize(job.est_output_mb);
 return inputSize || estimatedSize ? [inputSize && inputSize + " input",
  estimatedSize ? estimatedSize + " estimated output" : "Output estimate unavailable"].filter(Boolean).join(" · ") : null;
}
function liveCard(job, previous = null) {
 const card = el("section", "card live-job spacer-bot");
 const head = el("div", "card-label");
 const pct = measuredProgress(job.progress_pct), knownProgress = pct !== null;
 const waiting = !knownProgress && job.transfer_state === "waiting";
 const stale = !knownProgress && job.transfer_state === "stale";
 const pctLabel = el("span", job.is_paused || stale ? "pill warn" : waiting ? "pill info" : "pill ok", job.is_paused ? "Paused" : knownProgress ? (job.progress_estimated ? "≈" : "") + fmtNum(pct, "%", 1) : stale ? "No recent update" : waiting ? "Waiting" : "Active");
 head.append(el("span", "", "Active Job · " + titleCase(job.stage)), pctLabel);
 const metrics = el("div", "cell-sub");
 if (job.category === "nsfw") metrics.append(el("span", "pill crit", "🔞 NSFW"));
 const scan = nsfwScanLabel(job.nsfw_scan);
 if (scan) metrics.append(el("span", "pill " + scan.style, scan.text));
 // A resolved preset is a recipe, not evidence of the running codec. The
 // backend exposes only the actual encoder's command-derived codec.
 if (job.stage === "encode") {
  const codec = typeof job.codec === "string" && job.codec.trim() ? job.codec : "Unknown";
  metrics.append(el("span", "pill info", "Actual codec: " + codec));
  const fallback = av1FallbackLabel(job.av1_trial, job.codec);
  if (fallback) metrics.append(el("span", "pill warn", fallback));
 }
 for (const metric of [job.preset && "Preset: " + job.preset, job.fps != null && fmtNum(job.fps, " FPS", 1), job.speed, job.bitrate, job.eta_seconds != null && (job.progress_estimated ? "Est. ETA " : "ETA ") + fmtDur(job.eta_seconds), fmtDur(job.elapsed_seconds) + " elapsed"]) {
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
  const progressLoss = job.stage === "encode" ? " Partial encode progress will be lost; encoding will start from the beginning if retried." : "";
  const body = requeue
   ? "The active job will move to the end of the queue." + progressLoss
   : "The active job will be removed from the queue." + progressLoss + " Choose Cancel & requeue instead to keep the job for later.";
  actions.append(btn(label, async () => {
   if (await confirmDialog({ title: label + "?", body, confirmText: label, danger: true })) {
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
  // The foreground job shares the Pipeline card's measured fragment data.
  // Display it separately from byte progress; missing/invalid counts stay hidden.
  const part = job.fragment_index, parts = job.fragment_count;
  if (Number.isSafeInteger(part) && Number.isSafeInteger(parts) && part >= 0 && parts > 0 && part <= parts) {
   card.append(el("div", "kpi-meta num", `Part ${part} of ${parts}`));
  }
 }
 if (knownProgress) {
  const bar = svgBar(pct, !job.is_paused);
  card.append(bar);
  paintConfirmedProgress("overview:active", progressIdentity(job), pct, !job.is_paused,
   bar, job.is_paused ? [] : [pctLabel], null, Boolean(job.progress_estimated));
 } else {
  stopProgressMotion("overview:active");
  if (job.is_paused || waiting || stale) {
   const idle = el("div", "stage-unknown-idle");
   idle.setAttribute("aria-hidden", "true");
   card.append(idle);
  } else {
   const moving = el("progress", "stage-unknown-progress");
   moving.max = 100;
   moving.setAttribute("aria-label", `${job.stage} progress unknown`);
   card.append(moving);
  }
 }
 card.append(metrics);
 const sizeLabel = activeJobSizeLabel(job);
 if (sizeLabel) card.append(el("div", "kpi-meta", sizeLabel));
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

function renderOverview(d) {
 const ramPct = ramUsagePct(d.memory);
 // Break the trace on missing data; a gap is not a measured RAM drop.
 if (ramPct == null) S.ramRing.length = 0;
 else {
  S.ramRing.push(ramPct);
  if (S.ramRing.length > 30) S.ramRing.shift();
 }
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
   btn("Drain", async () => {
    const enabled = actions.querySelector(".ops-drain-toggle")?.getAttribute("aria-pressed") !== "true";
    const result = await mutate("/api/ops/drain", { enabled });
    toast(result.message, "ok");
   }, "btn sm warn ops-drain-toggle"),
   btn("Compare frames", compareFrames, "btn sm"),
   btn("Refresh", refresh, "btn sm ghost"),
   pSel
  );
 }
 const drain = actions.querySelector(".ops-drain-toggle");
 if (drain) {
  const enabled = d.drain_state === "drained" || d.draining;
  drain.textContent = enabled ? "Turn drain off" : "Turn drain on";
  drain.setAttribute("aria-pressed", String(Boolean(enabled)));
 }
 const root = $("view-root");
 const kpi = Array.from(root.children).find(node => node.id === "overview-kpi-grid") || el("section", "kpi-grid");
 kpi.id = "overview-kpi-grid";
 // RAM's sparkline changes on every measured poll. Keep the grid and
 // only replace a static card when its displayed data actually changes.
 const mountKpi = (index, key, build) => {
  const previous = kpi.children[index];
  if (key !== null && previous?.getAttribute("data-overview-kpi-key") === key) return;
  const card = build();
  if (key !== null) card.setAttribute("data-overview-kpi-key", key);
  if (previous) { kpi.insertBefore(card, previous); previous.remove(); }
  else kpi.append(card);
 };
 const mCard = el("article", "card");
 const mHead = el("div", "card-label"); mHead.append(el("span", "", "Container Memory"), el("span", "pill", d.memory?.source || (ramPct == null ? "unavailable" : "ram")));
 const mBody = el("div", "kpi-body"), mTxt = el("div");
 const memory = d.memory;
 const raw = memory?.raw_used_bytes, limit = memory?.limit_bytes, working = memory?.used_bytes;
 // Railway and the kernel charge file cache to memory.current; the main
 // dashboard gauge instead subtracts inactive_file. Keep both observations
 // visible, without treating reclaimable cache as guaranteed free capacity.
 const measuredCgroup = memory?.explicit_limit === true && ["cgroup_v1", "cgroup_v2"].includes(memory.source)
  && Number.isFinite(raw) && Number.isFinite(limit) && Number.isFinite(working)
  && raw >= working && working >= 0 && limit > 0;
 mTxt.append(el("div", "kpi-val num", working == null && ramPct == null ? "Memory usage unavailable" : fmtBytes(working)),
  el("div", "kpi-meta num", measuredCgroup
   ? `Working set (cache-adjusted) · of ${fmtBytes(limit)}`
   : `of ${fmtBytes(limit)} · ${fmtBytes(memory?.free_bytes)} free`));
 if (measuredCgroup) {
  mTxt.append(el("div", "kpi-meta num", `Raw cgroup charge: ${fmtBytes(raw)} (${(raw / limit * 100).toFixed(1)}%)`),
   el("div", "kpi-meta num", `Raw limit margin: ${fmtBytes(Math.max(0, limit - raw))}`));
 }
 mBody.append(svgGauge(ramPct), mTxt);
 mCard.append(mHead, mBody);
 if (ramPct != null) mCard.append(svgSpark(S.ramRing, ramPct));
 mountKpi(0, null, () => mCard);
 const { pct: dPct, free: dFree } = diskDisplayMetrics(d.disk);
 const separateVolumes = Array.isArray(d.disk?.volumes) ? d.disk.volumes : [];
 const diskTitle = separateVolumes.length ? "Disk Space · App" : "Disk Space";
 const diskFree = dFree == null ? "Free space unavailable" : fmtBytes(dFree) + " free";
 const diskUsed = `${fmtBytes(d.disk?.used_bytes)} / ${fmtBytes(d.disk?.limit_bytes)}`;
 const volumes = separateVolumes.map(volume =>
  `${volume.name}: ${fmtBytes(volume.free_bytes)} free / ${fmtBytes(volume.limit_bytes)}`);
 mountKpi(1, JSON.stringify([dPct, diskTitle, diskFree, diskUsed, volumes]), () => {
  const card = el("article", "card");
  card.append(el("div", "card-label", diskTitle));
  const body = el("div", "kpi-body"), txt = el("div");
  txt.append(el("div", "kpi-val num", diskFree), el("div", "kpi-meta num", diskUsed));
  body.append(svgGauge(dPct), txt);
  card.append(body);
  for (const volume of volumes) card.append(el("div", "kpi-meta num", volume));
  return card;
 });
 const queueStatus = d.drain_state === "drained" ? "Drained & safe to deploy/restart" : d.draining ? "Draining" : d.paused ? "Paused" : "Running";
 const queueCount = `${d.queue_length} job${d.queue_length === 1 ? "" : "s"}`;
 const presetName = `Configured preset: ${d.active_preset?.name || "Custom"}`, presetSummary = d.active_preset?.summary || "";
 mountKpi(2, JSON.stringify([queueStatus, queueCount, presetName, presetSummary]), () => {
  const card = el("article", "card"), head = el("div", "card-label");
  head.append(el("span", "", "Queue"), el("span", "pill " + (queueStatus === "Running" ? "ok" : "warn"), queueStatus));
  card.append(head, el("div", "kpi-val num", queueCount), el("div", "kpi-meta", presetName), el("div", "kpi-meta mono", presetSummary));
  return card;
 });
 const today = d.today || {};
 mountKpi(3, JSON.stringify([today.jobs || 0, today.saved_bytes, today.avg_savings_pct, today.output_bytes]), () => renderTodayOutput(today));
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
 // Daily savings change far less often than live encode/memory telemetry.
 // Compare only the fields used by the chart and leave an identical SVG
 // mounted so each SSE refresh doesn't rebuild its bars, labels and tooltips.
 const chartKey = JSON.stringify(Array.isArray(d.daily)
  ? d.daily.map(row => [row?.date, row?.saved_gb, row?.jobs]) : []);
 let chHead = Array.from(root.children).find(node => node.id === "overview-savings-heading");
 if (!chHead) {
  chHead = el("div", "section-head");
  chHead.id = "overview-savings-heading";
  chHead.append(el("h2", "", "14-Day Compression Savings (GB)"));
 }
 let chCard = Array.from(root.children).find(node => node.getAttribute("data-overview-daily-chart-key") === chartKey);
 if (!chCard) {
  chCard = el("section", "card");
  chCard.setAttribute("data-overview-daily-chart-key", chartKey);
  chCard.append(svgDailyChart(d.daily));
 }
 const preflight = renderPreflightStatus(d.preflight);
 const job = d.active_job;
 const actionKey = job?.id == null ? null : JSON.stringify([job.id, job.stage, Boolean(job.is_paused), job.can_cancel !== false]);
 const prior = root.firstElementChild;
 const keepActive = actionKey !== null && prior?.getAttribute("data-overview-action-key") === actionKey;
 const activeCard = job ? liveCard(job, keepActive ? prior : null) : null;
 if (!job) stopProgressMotion("overview:active");
 if (activeCard && actionKey !== null) activeCard.setAttribute("data-overview-action-key", actionKey);
 const desired = [...(activeCard ? [activeCard] : []), ...(d.governor ? [cockpit(root, d)] : []), kpi, strip, stHead, ...(preflight ? [preflight] : []), stages, chHead, chCard];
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
 const pct = measuredProgress(stage?.progress), knownProgress = pct !== null;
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
 const fallback = kind === "encode" ? av1FallbackLabel(stage.av1_trial, stage.codec) : null;
 if (stage.ram?.ram_launch_tier || stage.preset || stage.codec || stage.category === "nsfw" || scan || fallback) {
  const badges = el("div", "stage-badges");
  if (stage.ram?.ram_launch_tier) {
   const ram = stage.ram;
   badges.append(el("span", "pill info", ram.ram_launch_tier + " · " + ram.ram_launch_reason + " · " + ram.ram_governor_state + " · " + ram.ram_effective_threads + " threads"));
  }
  if (stage.preset) badges.append(el("span", "pill info", stage.preset));
  if (stage.codec) badges.append(el("span", "pill mono", stage.codec));
  if (fallback) badges.append(el("span", "pill warn", fallback));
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
  const part = stage.fragment_index, parts = stage.fragment_count;
  if (Number.isSafeInteger(part) && Number.isSafeInteger(parts) && part >= 0 && parts > 0 && part <= parts) {
   card.append(el("div", "kpi-meta num", `Part ${part} of ${parts}`));
  }
 }
 if (knownProgress) {
  const bar = svgBar(pct, !paused);
  card.append(bar);
  paintConfirmedProgress("overview:" + kind, progressIdentity(stage), pct, !paused, bar, paused ? [] : [pctLabel], null, Boolean(stage.progress_estimated));
 } else {
  stopProgressMotion("overview:" + kind);
  if (paused || waiting || stale) {
   // No measured percentage exists, and a stationary transfer should not
   // appear to advance. The adjacent status pill explains why it is idle.
   const idle = el("div", "stage-unknown-idle");
   idle.setAttribute("aria-hidden", "true");
   card.append(idle);
  } else {
   const moving = el("progress", "stage-unknown-progress");
   moving.max = 100;
   moving.setAttribute("aria-label", isPrefetch ? "Prefetch progress unknown" : `${label} progress unknown`);
   card.append(moving);
  }
 }
 const foot = el("div", "stage-foot num");
 foot.append(el("span", "", stage.speed ? `Speed ${stage.speed}` : stale ? "No recent progress" : waiting ? "Waiting for progress" : "Active"),
  el("span", "", stage.eta != null ? `${stage.progress_estimated ? "Est. ETA" : "ETA"} ${fmtDur(stage.eta)}` : "ETA —"));
 card.append(foot);
 return card;
}

export { nsfwScanLabel, liveCard, renderOverview, updatePreflightIdle, renderPreflightStatus, renderTodayOutput, renderPipelineStage, measuredProgress, activeJobSizeLabel };
