import { req, reqSnapshot } from "../api.js";
import { svgDailyChart } from "../charts.js";
import { historyQueryParams, refresh, secondaryPanelPlaceholder } from "../router.js";
import { DASHBOARD_PRIVACY, S } from "../store.js";
import { $, btn, el, fmtBytes, fmtDur, fmtNum, fmtTime, kpiCard, makeTable, studio, toast, tone } from "../ui.js";
import { analyticsCard } from "./ops.js";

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
// Only a user-selected local SRT, never an API request or a generated transcript.
function parseLocalSrt(text) {
 const normalized = String(text).replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n").trim();
 if (!normalized || normalized.length > 1048576) throw new Error("Choose a non-empty SRT up to 1 MiB.");
 const blocks = normalized.split(/\n[ \t]*\n+/);
 if (blocks.length > 10000) throw new Error("Too many subtitle cues.");
 const stamp = /^(\d{2}):([0-5]\d):([0-5]\d),(\d{3})$/;
 const seconds = value => {
  const m = stamp.exec(value);
  if (!m) throw new Error("Invalid SRT timestamp.");
  return Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3]) + Number(m[4]) / 1000;
 };
 return blocks.map(block => {
  const lines = block.split("\n");
  if (/^\d+$/.test(lines[0].trim())) lines.shift();
  const range = (lines.shift() || "").trim().split(/\s+-->\s+/);
  if (range.length !== 2) throw new Error("Invalid SRT cue timing.");
  const start = seconds(range[0]), end = seconds(range[1]), caption = lines.join("\n").trim();
  if (end <= start || !caption || caption.length > 2048) throw new Error("Invalid SRT cue.");
  // VTTCue accepts limited markup; treat local speech transcription as text.
  const plain = caption.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  return { start, end, text: plain };
 });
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
 let localTrack = null, subtitleGeneration = 0;
 const subtitleTools = el("div", "cell-actions watch-local-subtitles"), subtitlePicker = el("input");
 const subtitleStatus = el("span", "kpi-meta", "Local SRT · no upload");
 subtitleStatus.setAttribute("role", "status");
 subtitlePicker.type = "file"; subtitlePicker.accept = ".srt";
 subtitlePicker.setAttribute("aria-label", "Load local SRT subtitles");
 const removeCues = () => {
  if (!localTrack) return;
  localTrack.mode = "hidden";
  for (const cue of Array.from(localTrack.cues || [])) localTrack.removeCue(cue);
  localTrack.mode = "disabled";
 };
 const clearSubtitles = () => {
  subtitleGeneration++;
  subtitlePicker.value = "";
  removeCues();
  clearSubtitleBtn.disabled = true;
  subtitleStatus.textContent = "Local SRT · no upload";
 };
 const clearSubtitleBtn = btn("Clear local subtitles", clearSubtitles, "btn xs");
 clearSubtitleBtn.disabled = true;
 subtitlePicker.onchange = async () => {
  const file = subtitlePicker.files?.[0], generation = ++subtitleGeneration;
  subtitlePicker.value = "";
  if (!file) return;
  let replacingCues = false;
  try {
   if (!/\.srt$/i.test(file.name) || file.size > 1048576) throw new Error("Choose an SRT up to 1 MiB.");
   const cues = parseLocalSrt(await file.text());
   if (closed || generation !== subtitleGeneration) return;
   if (typeof video.addTextTrack !== "function" || typeof VTTCue !== "function")
    throw new Error("Local subtitles are not supported in this browser.");
   const nativeCues = cues.map(c => new VTTCue(c.start, c.end, c.text));
   if (!localTrack) localTrack = video.addTextTrack("subtitles", "English (local SRT)", "en");
   replacingCues = true;
   removeCues();
   localTrack.mode = "hidden";
   for (const cue of nativeCues) localTrack.addCue(cue);
   localTrack.mode = "showing";
   clearSubtitleBtn.disabled = false;
   subtitleStatus.textContent = cues.length + " local cues loaded · select CC to hide";
  } catch (_) {
   if (closed || generation !== subtitleGeneration) return;
   if (replacingCues) { removeCues(); clearSubtitleBtn.disabled = true; }
   // Never turn a bad local captions file into a video playback error.
   subtitleStatus.textContent = "Unable to load SRT. Use a valid matching file up to 1 MiB.";
  }
 };
 subtitleTools.append(subtitlePicker, clearSubtitleBtn, subtitleStatus);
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
  if (useOriginal !== original || alternate !== compatible) clearSubtitles();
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
 dialog.append(variants, sourceHint, video, playbackStatus, tools, subtitleTools, notice);
 dialog.addEventListener("close", () => {
  if (closed) return;
  saveBookmark();
  closed = true;
  historyWatchCount = Math.max(0, historyWatchCount - 1);
  cancelDiagnostic();
  clearSubtitles();
  video.pause();
  video.removeAttribute("src");
  video.load();
  pumpHistoryThumbs();
 });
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
const HISTORY_PAGER_STATE = new WeakMap();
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
 const wrapped = d.wrapped_report_enabled === true
  ? viewActions.querySelector(".history-wrapped") || btn("Wrapped", () => openWrappedModal(), "btn sm history-wrapped")
  : null;
 if (refreshHistory.parentNode === viewActions) {
  // Preserve the manual refresh control and its focus while replacing the
  // export button's frozen count/query with the new committed snapshot.
  for (const child of Array.from(viewActions.children)) if (child !== refreshHistory && child !== wrapped) child.remove();
  viewActions.insertBefore(expBtn, refreshHistory);
  if (wrapped && wrapped.parentNode !== viewActions) viewActions.append(wrapped);
 } else {
  viewActions.replaceChildren(expBtn, refreshHistory, ...(wrapped ? [wrapped] : []));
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
 const tbl = reuseTable ? oldTable : items.length ? makeTable(["Job", "Preset / Codec", "Size", "Saved", "SSIM", "Encode Time", "Completed"], items.map((r, idx) => {
  const tr = el("tr"), nm = el("td", "cell-name history-job" + (r.history_id ? " has-media" : "")), tags = el("div", "cell-sub history-actions");
  if (thumbKeys[idx]) tr.dataset.historyRow = thumbKeys[idx];
  nm.append(el("div", "history-name", r.name || "—"));
  if (r.history_id) {
   tags.append(btn("Watch", () => watch(r), "btn xs primary"), downloadLink(r.history_id));
   if (d.job_timeline_enabled === true) tags.append(btn("Timeline", () => openTimelineModal(r.history_id, r), "btn xs ghost"));
   nm.prepend(historyThumb(r, tags, thumbKeys[idx]));
   if (d.storyboard_enabled === true) attachStoryboardHover(nm, r.history_id, tags);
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
   body.replaceChildren();
   const item = (snap.items || []).find((r) => r.job_id === jobId || r.meta?.history_id === jobId || (Array.isArray(r.meta?.history_ids) && r.meta.history_ids.includes(jobId)));
   if (!item) {
    body.append(el("p", "kpi-meta", snap.enabled ? "No timeline recorded for this job." : "Timeline recording is off (enable job_timeline_enabled)."));
    return dialog;
   }
   // Only confirmed delivery events carry an exact History identity.
   // Encoding passes and background uploads can overlap; a slice between
   // two delivery events would not establish ownership of the other stages.
   const result = historyResult?.history_id === jobId ? historyResult : null;
   const linkedResult = Boolean(result || item.job_id !== jobId);
   let wholeJob = !linkedResult;
   const events = Array.isArray(item.events) ? item.events : [];
   const appendEvent = ev => {
    body.append(el("div", "timeline-row", `${ev.stage} · ${ev.duration_ms ?? "—"}ms · RAM ${ev.peak_ram_mb ?? "—"}MB · ${ev.avg_fps ?? "—"} fps ${ev.ffmpeg_args_hash ? "[" + ev.ffmpeg_args_hash + "]" : ""}`));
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
     }
     const delivery = events.filter(ev => ev.stage === "delivered" && ev.history_id === jobId);
     if (delivery.length) delivery.forEach(appendEvent);
     else body.append(el("p", "kpi-meta", "This result's delivery event is no longer retained or was not recorded."));
     body.append(el("p", "kpi-meta", "Other stages are recorded at job level and may belong to another output."));
     return;
    }
    body.append(el("strong", "", "Whole job · all retained stages"));
    events.forEach(appendEvent);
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
 let strip = null, pinned = false;
 const show = () => {
  if (!strip) {
   strip = el("img", "storyboard-strip");
   strip.src = `/api/history/storyboard/${encodeURIComponent(historyId)}`;
   strip.alt = "History storyboard strip";
   strip.loading = "lazy";
  }
  if (!strip.parentNode) targetEl.append(strip);
  toggle?.setAttribute("aria-expanded", "true");
 };
 const hide = () => {
  if (strip && strip.parentNode) strip.remove();
  toggle?.setAttribute("aria-expanded", "false");
 };
 const toggle = actions ? btn("Storyboard", () => {
  pinned = !pinned;
  toggle.setAttribute("aria-pressed", String(pinned));
  if (pinned) show();
  else hide();
 }, "btn xs ghost") : null;
 if (toggle) {
  toggle.setAttribute("aria-expanded", "false");
  toggle.setAttribute("aria-pressed", "false");
  actions.append(toggle);
 }
 // Touch has no persistent hover. Only explicit activation should reveal a
 // strip on a phone; keyboard users can use the same native button.
 targetEl.addEventListener("pointerenter", event => {
  if (event?.pointerType !== "touch") show();
 });
 targetEl.addEventListener("pointerleave", () => { if (!pinned) hide(); });
}

export { parseExportedMediaList, previewExportedMediaList, downloadLink, HISTORY_THUMB_TILES, HISTORY_THUMB_TILE_LIMIT, WATCH_POSITIONS, WATCH_POSITION_LIMIT, HISTORY_THUMB_PENDING, HISTORY_THUMB_ENTRIES, historyThumbObserver, activeHistoryThumb, historyWatchCount, pumpHistoryThumbs, releaseHistoryThumb, observeHistoryThumb, disposeHistoryThumb, interruptHistoryThumb, stopHistoryThumbWork, pruneHistoryThumbTiles, historyThumb, watch, exportHistoryCsv, HISTORY_TABLE_SIGNATURES, renderHistory, openTimelineModal, openWrappedModal, attachStoryboardHover };
