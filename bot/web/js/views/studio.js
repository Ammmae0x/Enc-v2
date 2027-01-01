import { cockpit } from "./cockpit.js";
import { mutate, req } from "../api.js";
import { paintConfirmedProgress, progressIdentity, stopProgressMotion, svgBar } from "../charts.js";
import { closeSSE, go, updateChrome } from "../router.js";
import { LIVE, S } from "../store.js";
import { $, btn, el, fmtDur, fmtNum, studio } from "../ui.js";
import { nsfwScanLabel, updatePreflightIdle, measuredProgress, activeJobSizeLabel } from "./overview.js";
import { compareFrames } from "./studio_compare.js";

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
  // Server frame age belongs to the received response, not the later image decode.
  const receivedAt = Date.now();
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
  LIVE.lastUpdatedAt = isStale ? (ageSec == null ? null : new Date(receivedAt - ageSec * 1000)) : new Date();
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
 if (ov.governor) {
  const strip = cockpit(e.root, ov);
  if (!strip.isConnected) e.root.prepend(strip);
 }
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
 const pctNum = measuredProgress(job.progress_pct);
 const estimated = Boolean(job.progress_estimated);
 e.pctVal.textContent = pctNum != null ? `${estimated ? "≈" : ""}${pctNum.toFixed(1)}%` : "—";
 const procStr = job.processed_seconds != null ? fmtDur(job.processed_seconds) : "—";
 const durStr = job.duration_seconds != null ? fmtDur(job.duration_seconds) : "—";
 e.videoTs.textContent = `${procStr} / ${durStr}`;
 e.pbar.setAttribute("aria-valuenow", String(pctNum ?? 0));
 e.pbarFill.setAttribute("width", (pctNum ?? 0).toFixed(1));
 e.pbarFill.setAttribute("class", pctNum !== null && !LIVE.paused ? "pbar-fill active" : "pbar-fill");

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
  e.pbar, [e.pctVal, e.quickPct], e.pbarFill, estimated);
 if (pctNum == null) {
  e.pbar.removeAttribute("aria-valuenow");
  e.pbar.removeAttribute("aria-valuetext");
 }
 e.elapsedVal.textContent = fmtDur(job.elapsed_seconds);
 const sizeLabel = activeJobSizeLabel(job);
 e.sizeVal.textContent = sizeLabel || "";
 e.sizeRow.hidden = sizeLabel === null;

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

function openPresetComposer(baseCmd = "") {
 const dialog = studio("Visual Preset Composer");
 const codec = el("select");
 for (const v of ["libx265", "libx264", "libsvtav1"]) codec.append(Object.assign(el("option", "", v), { value: v }));
 const bitDepth = el("select");
 for (const v of ["8", "10"]) bitDepth.append(Object.assign(el("option", "", `${v}-bit`), { value: v }));
 const crf = el("input"); crf.type = "range"; crf.min = "14"; crf.max = "36"; crf.value = "24";
 const crfVal = el("span", "pill num", "CRF 24");
 crf.addEventListener("input", () => { crfVal.textContent = "CRF " + crf.value; updatePreview(); });
 const speed = el("select");
 for (const v of ["fast", "medium", "slow"]) speed.append(Object.assign(el("option", "", v), { value: v }));
 const av1Speeds = [["9", "AV1 P9 (Railway-oriented)"], ["10", "AV1 P10 (faster)"]].map(([value, label]) =>
  Object.assign(el("option", "", label), { value, hidden: true, disabled: true }));
 speed.append(...av1Speeds);
 speed.value = "medium";
 const qualityHint = el("p", "kpi-meta", "H.264 / HEVC draft: CRF 14–36. Lower values target higher quality.");
 let previousCodec = codec.value, h26xCrf = crf.value, av1Crf = "38", h26xSpeed = speed.value, av1Speed = "9";
 const switchQualityControls = () => {
  const isAv1 = codec.value === "libsvtav1";
  const wasAv1 = previousCodec === "libsvtav1";
  if (isAv1 !== wasAv1) {
   if (wasAv1) {
    av1Crf = crf.value;
    av1Speed = speed.value;
    crf.min = "14"; crf.max = "36"; crf.value = h26xCrf;
    if (av1Speeds.some(option => option.value === speed.value)) speed.value = h26xSpeed;
   } else {
    h26xCrf = crf.value;
    h26xSpeed = speed.value;
    for (const option of av1Speeds) option.hidden = option.disabled = false;
    crf.min = "0"; crf.max = "63"; crf.value = av1Crf;
    speed.value = av1Speed;
   }
   if (wasAv1) {
    for (const option of av1Speeds) option.hidden = option.disabled = true;
   }
   crfVal.textContent = "CRF " + crf.value;
   qualityHint.textContent = isAv1
    ? "SVT-AV1 draft: CRF 0–63; P9 / CRF 38 is a starting point, not a quality match. Validate your source."
    : "H.264 / HEVC draft: CRF 14–36. Lower values target higher quality.";
  }
  previousCodec = codec.value;
  updatePreview();
 };
 const scale = el("select");
 for (const [lbl, v] of [["Native", "keep"], ["1080p", "-2:1080"], ["720p", "-2:720"], ["480p", "-2:480"]]) {
  scale.append(Object.assign(el("option", "", lbl), { value: v }));
 }
 const hdr = el("select");
 for (const v of ["off", "auto", "hable", "mobius", "preserve"]) hdr.append(Object.assign(el("option", "", v), { value: v }));
 const denoise = el("select");
 for (const v of ["off", "light", "medium"]) denoise.append(Object.assign(el("option", "", v), { value: v }));
 const lufs = el("select");
 for (const v of ["passthrough", "cinema", "streaming", "voice"]) lufs.append(Object.assign(el("option", "", v), { value: v }));
 const hygiene = el("input"); hygiene.type = "checkbox";
 const preview = el("pre", "cmd-preview");
 const diffBox = el("p", "kpi-meta");
 const warnBox = el("p", "kpi-meta");

 let canCopy = false, templateCommand = "";
 const copyButton = btn("Copy Command", () => {
  if (canCopy) return navigator.clipboard?.writeText(preview.textContent);
 }, "btn sm primary", () => !canCopy);
 const copyTemplateButton = btn("Copy Preset Template", () => {
  if (canCopy) return navigator.clipboard?.writeText(templateCommand);
 }, "btn sm", () => !canCopy);
 const retryButton = btn("Retry planner", () => {
  planKey = null;
  updatePreview(true);
 }, "btn sm");
 retryButton.hidden = true;
 let planKey = null, extra = [], debounce = null, requestController = null, revision = 0, closed = false;
 // Quote FFmpeg argv (notably filter graphs) as individual POSIX shell arguments.
 const quoteArg = value => {
  const token = String(value);
  return /^[A-Za-z0-9_@%+=:,./-]+$/.test(token) ? token : "'" + token.replace(/'/g, "'\\''") + "'";
 };
 const renderPreview = () => {
  const pixFmt = bitDepth.value === "10" ? "yuv420p10le" : "yuv420p";
  // SVT-AV1 takes numeric speed presets, unlike x264/x265. Match the
  // encoder's existing software fallback mapping for these three labels.
  const preset = codec.value === "libsvtav1" ? ({fast:"8", medium:"6", slow:"4", "9":"9", "10":"10"}[speed.value] || "9") : speed.value;
  const options = ["-c:v", codec.value, "-preset", preset, "-crf", crf.value, "-pix_fmt", pixFmt, ...extra].map(quoteArg);
  const cmdStr = ["ffmpeg", "-i", "input.mkv", ...options, "output.mkv"].join(" ");
  // The Preset Editor needs explicit input/output placeholders. Construct
  // them independently instead of replacing filenames inside filter args.
  templateCommand = ["ffmpeg", "-i", '"{}"', ...options, '"{}"'].join(" ");
  preview.textContent = cmdStr;
  diffBox.textContent = baseCmd ? (cmdStr === baseCmd ? "Identical to base preset." : "Modified vs base preset: " + baseCmd.slice(0, 64)) : "New composed command.";
 };
 const updatePreview = (immediate = false) => {
  if (closed) return;
  const payload = {
   container: "mkv",
   hdr_mode: hdr.value,
   denoise_preset: denoise.value,
   scale_filter: scale.value,
   loudness_profile: lufs.value,
   hygiene_tags: hygiene.checked,
  };
  // CRF, codec, bit depth and encoder speed only change local argv; no server
  // planner call is necessary if its own inputs have not changed.
  const key = JSON.stringify(payload);
  if (key === planKey) {
   renderPreview();
   return;
  }
  planKey = key;
  const generation = ++revision;
  if (debounce !== null) clearTimeout(debounce);
  requestController?.abort();
  requestController = null;
  extra = [];
  canCopy = false;
  copyButton.disabled = copyTemplateButton.disabled = true;
  retryButton.hidden = true;
  warnBox.textContent = "Validating Studio options…";
  renderPreview();
  const requestPlan = async () => {
   debounce = null;
   const controller = new AbortController();
   requestController = controller;
   try {
    const res = await req("/api/studio/plan", payload, controller.signal);
    if (closed || generation !== revision || controller.signal.aborted) return;
    if (!Array.isArray(res?.ffmpeg_args)) throw new Error("Invalid Studio plan");
    extra = res.ffmpeg_args;
    canCopy = true;
    warnBox.textContent = (res?.plan?.warnings || []).join(" · ") || "No validation warnings.";
   } catch (_) {
    if (closed || generation !== revision || controller.signal.aborted) return;
    // The base command does not contain options that require the planner.
    // In failure cases, keep the local preview but don't offer a misleading
    // copy when the selected filters or hygiene settings are missing.
    canCopy = payload.scale_filter === "keep" && payload.hdr_mode === "off"
     && payload.denoise_preset === "off" && payload.loudness_profile === "passthrough" && !payload.hygiene_tags;
    warnBox.textContent = canCopy ? "Base command only (server Studio planner unavailable)."
     : "Planner unavailable. Selected Studio options are missing from the preview. Retry before copying.";
    retryButton.hidden = false;
   } finally {
    if (!closed && generation === revision && !controller.signal.aborted) {
     requestController = null;
     copyButton.disabled = copyTemplateButton.disabled = !canCopy;
     renderPreview();
    }
   }
  };
  if (immediate === true) requestPlan();
  else debounce = setTimeout(requestPlan, 180);
 };
 dialog.addEventListener("close", () => {
  closed = true;
  ++revision;
  if (debounce !== null) clearTimeout(debounce);
  requestController?.abort();
 }, { once: true });

 codec.addEventListener("change", switchQualityControls);
 for (const ctl of [bitDepth, speed, scale, hdr, denoise, lufs, hygiene]) ctl.addEventListener("change", () => updatePreview());
 const grid = el("div", "studio-grid");
 const wrap = (label, node) => { const f = el("label", "field"); f.append(el("span", "field-label", label), node); return f; };
 grid.append(
  wrap("Codec", codec),
  wrap("Bit Depth", bitDepth),
  wrap("Quality", (() => { const r = el("div", "cell-actions"); r.append(crf, crfVal); return r; })()),
  wrap("Preset Speed", speed),
  wrap("Scale", scale),
  wrap("HDR → SDR", hdr),
  wrap("Denoise", denoise),
  wrap("Audio LUFS", lufs),
  wrap("Subtitle/ISO-639 Hygiene", hygiene),
 );
 dialog.append(grid, qualityHint, el("div", "card-label", "Live FFmpeg Command"), preview, diffBox, warnBox);
 const copyActions = el("div", "toolbar");
 copyActions.append(copyButton, copyTemplateButton, retryButton);
 dialog.append(copyActions, el("p", "kpi-meta", "Paste the preset template into the Preset Editor, then Validate & Save."));
 updatePreview(true);
 return dialog;
}

export { compareFrames, clearLiveTimer, abortLiveFetch, revokeLiveUrl, discardLiveFrame, resetLiveFrame, shouldAutoRefreshLive, renderLiveBadge, setLiveBadge, fmtClockHMS, clearLiveAgeTimer, updateLiveFrameAge, syncLiveAgeTimer, updateLiveFrameMeta, scheduleLiveTimer, fetchLiveFrame, teardownLive, setLiveInterval, mountLive, updateLive, renderLive, openPresetComposer };
