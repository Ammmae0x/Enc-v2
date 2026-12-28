import { req } from "../api.js";
import { $, btn, el, studio, svg } from "../ui.js";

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

export { compareFrames };
