import { mutate, req } from "../api.js";
import { paintConfirmedProgress, progressIdentity, stopProgressMotion, svgBar } from "../charts.js";
import { closeSSE, go, updateChrome } from "../router.js";
import { LIVE, S } from "../store.js";
import { $, btn, el, fmtDur, fmtNum, studio, svg } from "../ui.js";
import { nsfwScanLabel, updatePreflightIdle } from "./overview.js";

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
 speed.value = "medium";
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
  const preset = codec.value === "libsvtav1" ? ({fast:"8", medium:"6", slow:"4"}[speed.value] || "6") : speed.value;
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

 for (const ctl of [codec, bitDepth, speed, scale, hdr, denoise, lufs, hygiene]) ctl.addEventListener("change", () => updatePreview());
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
 dialog.append(grid, el("div", "card-label", "Live FFmpeg Command"), preview, diffBox, warnBox);
 const copyActions = el("div", "toolbar");
 copyActions.append(copyButton, copyTemplateButton, retryButton);
 dialog.append(copyActions, el("p", "kpi-meta", "Paste the preset template into the Preset Editor, then Validate & Save."));
 updatePreview(true);
 return dialog;
}

export { compareFrames, clearLiveTimer, abortLiveFetch, revokeLiveUrl, discardLiveFrame, resetLiveFrame, shouldAutoRefreshLive, renderLiveBadge, setLiveBadge, fmtClockHMS, clearLiveAgeTimer, updateLiveFrameAge, syncLiveAgeTimer, updateLiveFrameMeta, scheduleLiveTimer, fetchLiveFrame, teardownLive, setLiveInterval, mountLive, updateLive, renderLive, openPresetComposer };
